import logging
import time
from typing import List, Tuple, Optional, Any
import numpy as np

# Try importing MLX
try:
    import mlx.core as mx
    import mlx.nn as nn
    from mlx_lm.utils import generate_step
    MLX_AVAILABLE = True
except ImportError:
    MLX_AVAILABLE = False

logger = logging.getLogger(__name__)

class SpeculativeDecoding:
    """
    Implements speculative decoding for MLX models.
    Uses a small draft model to generate tokens and a large target model to verify them.
    Reference: https://arxiv.org/abs/2211.17192 (Leviathan et al.)
    """
    
    def __init__(self, target_model, target_tokenizer, draft_model, draft_tokenizer):
        if not MLX_AVAILABLE:
            raise RuntimeError("MLX is not available")
            
        self.target_model = target_model
        self.target_tokenizer = target_tokenizer
        self.draft_model = draft_model
        self.draft_tokenizer = draft_tokenizer
        
    def generate(
        self,
        prompt: str,
        max_tokens: int = 100,
        temp: float = 0.0,
        num_draft_tokens: int = 4
    ) -> str:
        """
        Generate text using speculative decoding.
        
        Args:
            prompt: The input prompt
            max_tokens: Maximum tokens to generate
            temp: Temperature for sampling (0.0 = greedy)
            num_draft_tokens: Number of draft tokens to generate per step
            
        Returns:
            Generated text string
        """
        # Tokenize prompt
        prompt_tokens = self.target_tokenizer.encode(prompt)
        prompt_tokens = mx.array(prompt_tokens)
        
        # We need the draft tokenizer to match target tokenizer for this naive implementation
        # Ideally, we verify they invoke the same vocabulary or remap tokens.
        # For simplicity, we assume same tokenizer/vocab (common in model families like Qwen, Llama)
        
        input_ids = prompt_tokens
        full_generated_tokens = []
        
        # Caches
        # For true efficiency we need valid KV caches. 
        # Here we just pass None to let the model recompute (slow) or assume caller handles it.
        # Optimizing this requires deep integration with mlx-lm's cache management.
        
        while len(full_generated_tokens) < max_tokens:
            # 1. Generate K draft tokens
            draft_ids = self._generate_draft(input_ids, num_draft_tokens, temp)
            
            # 2. Get target logits for input + draft
            # Target needs to evaluate: input, input+draft[0], ..., input+draft[K-1]
            # to predict: draft[0], draft[1], ..., draft[K]
            
            # We run target model on the sequence [input_ids + draft_ids]
            # but we only care about the logits at positions corresponding to draft checks
            
            combined_input = mx.concatenate([input_ids, draft_ids], axis=0)
            
            # Forward pass on target
            logits, _ = self.target_model(combined_input[None, :])
            logits = logits[0] # remove batch dim
            
            # 3. Verification Loop
            accepted_count = 0
            for i in range(len(draft_ids)):
                # The token we want to verify is draft_ids[i]
                # The logit that predicted it came from position (len(input_ids) + i - 1)
                # But wait, input_ids ends at index len(input_ids)-1.
                # So the prediction for the FIRST draft token comes from the LAST token of input_ids.
                
                # Position of the logic that generated draft_ids[i]
                logit_pos = len(input_ids) + i - 1
                
                # Distribution from target model
                target_logits = logits[logit_pos]
                
                # Verify token
                # For greedy decoding (temp=0), check if max matches
                if temp == 0.0:
                    target_token = mx.argmax(target_logits).item()
                    if target_token == draft_ids[i].item():
                        accepted_count += 1
                        full_generated_tokens.append(target_token)
                    else:
                        # Rejected!
                        # Use the target token instead
                        full_generated_tokens.append(target_token)
                        # Update input_ids to include the corrected token
                        input_ids = mx.concatenate([input_ids, draft_ids[:i], mx.array([target_token])], axis=0)
                        break
                else:
                    # Non-greedy verification (simplified rejection sampling)
                    # p(x) / q(x) logic ... omitted for brevity in this initial pass
                    # Fallback to greedy for v1
                    target_token = mx.argmax(target_logits).item()
                    if target_token == draft_ids[i].item():
                        accepted_count += 1
                        full_generated_tokens.append(target_token)
                    else:
                        full_generated_tokens.append(target_token)
                        input_ids = mx.concatenate([input_ids, draft_ids[:i], mx.array([target_token])], axis=0)
                        break
            else:
                # All draft tokens accepted
                # We also have a prediction for the NEXT token from the last position
                # But to keep it simple, we just update input_ids
                input_ids = combined_input
                
                # Optionally sample one more token using the last logits
                last_logits = logits[-1]
                extra_token = mx.argmax(last_logits).item()
                full_generated_tokens.append(extra_token)
                input_ids = mx.concatenate([input_ids, mx.array([extra_token])], axis=0)
            
            if self.target_tokenizer.eos_token_id in full_generated_tokens:
                break
                
        return self.target_tokenizer.decode(full_generated_tokens)

    def _generate_draft(self, input_ids, n_draft, temp):
        # Naive autoregressive loop for draft
        current_ids = input_ids
        draft_tokens = []
        
        for _ in range(n_draft):
            logits, _ = self.draft_model(current_ids[None, :])
            next_token_logits = logits[0, -1, :]
            
            if temp == 0.0:
                 next_token = mx.argmax(next_token_logits).item()
            else:
                 # Random sample
                 next_token = mx.random.categorical(next_token_logits * (1/temp)).item()
                 
            draft_tokens.append(next_token)
            current_ids = mx.concatenate([current_ids, mx.array([next_token])], axis=0)
            
        return mx.array(draft_tokens)
