"""
Vertex AI Embedding Service

Generates text embeddings using Google Cloud Vertex AI for semantic product search.
Uses text-embedding-004 model (768 dimensions) for high-quality multilingual embeddings.
"""

import logging
import time
from typing import List, Optional
from google.cloud import aiplatform
from vertexai.language_models import TextEmbeddingModel, TextEmbeddingInput
from app.config import settings

logger = logging.getLogger(__name__)

# Batch path only (bulk sync / backfill, never a webhook): a transient Vertex
# error (503, quota blip, dropped connection) is retried with exponential
# backoff before the batch is given up as None. The single-text path is used
# by webhooks under a hard timeout and is deliberately not retried.
BATCH_MAX_ATTEMPTS = 3
BATCH_BACKOFF_SECONDS = 1.0


class EmbeddingService:
    """
    Service for generating text embeddings using Vertex AI.

    Features:
    - Batch processing (up to 250 texts per request)
    - Bounded retry with exponential backoff for batch requests
      (BATCH_MAX_ATTEMPTS); single-text calls are not retried
    - Failures return None rather than raising (callers keep the old vector)

    Note: calls are synchronous and the SDK applies no timeout of its own.
    Async callers must run them off the event loop under a deadline — see
    app.services.product_webhooks.generate_embedding_bounded.
    """

    def __init__(self):
        """Initialize Vertex AI client."""
        self.model_name = "text-embedding-004"  # Latest Google model (768 dims)
        self.dimension = 768  # Output dimension
        self.task_type = "SEMANTIC_SIMILARITY"  # Optimized for similarity search

        # Initialize Vertex AI (requires GOOGLE_APPLICATION_CREDENTIALS env var)
        try:
            aiplatform.init(
                project=settings.GCP_PROJECT_ID,
                location=settings.GCP_REGION,
            )
            self.model = TextEmbeddingModel.from_pretrained(self.model_name)
            logger.info(f"✅ Vertex AI Embedding Service initialized: {self.model_name}")
        except Exception as e:
            logger.error(f"❌ Failed to initialize Vertex AI: {e}")
            raise

    def generate_embedding(self, text: str) -> Optional[List[float]]:
        """
        Generate embedding for a single text.

        Args:
            text: Input text (product title + description)

        Returns:
            List of 768 float values, or None if error
        """
        if not text or not text.strip():
            logger.warning("Empty text provided, cannot generate embedding")
            return None

        try:
            # Truncate if too long (max 20,000 chars for text-embedding-004)
            text = text[:20000]

            # Create embedding input with task type
            inputs = [TextEmbeddingInput(
                text=text,
                task_type=self.task_type
            )]

            # Generate embedding
            embeddings = self.model.get_embeddings(inputs)

            if embeddings and len(embeddings) > 0:
                embedding_vector = embeddings[0].values
                logger.debug(f"Generated embedding: {len(embedding_vector)} dimensions")
                return embedding_vector
            else:
                logger.error("No embedding returned from Vertex AI")
                return None

        except Exception as e:
            logger.error(f"Error generating embedding: {e}")
            return None

    def generate_embeddings_batch(
        self,
        texts: List[str],
        batch_size: int = 250
    ) -> List[Optional[List[float]]]:
        """
        Generate embeddings for multiple texts in batches.

        Vertex AI supports up to 250 inputs per request for efficiency.

        Args:
            texts: List of input texts
            batch_size: Number of texts per batch (max 250)

        Returns:
            List of embeddings (same order as input), None for failed items
        """
        if not texts:
            return []

        all_embeddings = []
        total_batches = (len(texts) + batch_size - 1) // batch_size

        logger.info(f"🔄 Generating embeddings for {len(texts)} texts in {total_batches} batches")

        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            batch_num = (i // batch_size) + 1

            try:
                # Filter empty texts
                valid_texts = []
                valid_indices = []
                for idx, text in enumerate(batch):
                    if text and text.strip():
                        valid_texts.append(text[:20000])  # Truncate
                        valid_indices.append(idx)

                if not valid_texts:
                    logger.warning(f"Batch {batch_num}/{total_batches}: No valid texts")
                    all_embeddings.extend([None] * len(batch))
                    continue

                # Create inputs
                inputs = [
                    TextEmbeddingInput(text=text, task_type=self.task_type)
                    for text in valid_texts
                ]

                embeddings = self._get_embeddings_with_retry(inputs, batch_num, total_batches)

                # Map embeddings back to original batch order
                batch_embeddings = [None] * len(batch)
                for idx, embedding in zip(valid_indices, embeddings):
                    batch_embeddings[idx] = embedding.values

                all_embeddings.extend(batch_embeddings)
                logger.info(f"✅ Batch {batch_num}/{total_batches}: {len(valid_texts)} embeddings generated")

            except Exception as e:
                logger.error(f"❌ Batch {batch_num}/{total_batches} failed: {e}")
                # Return None for all items in failed batch
                all_embeddings.extend([None] * len(batch))

        logger.info(f"✅ Total embeddings generated: {sum(1 for e in all_embeddings if e is not None)}/{len(texts)}")
        return all_embeddings

    def _get_embeddings_with_retry(self, inputs, batch_num: int, total_batches: int):
        for attempt in range(1, BATCH_MAX_ATTEMPTS + 1):
            try:
                return self.model.get_embeddings(inputs)
            except Exception as e:
                if attempt == BATCH_MAX_ATTEMPTS:
                    raise
                delay = BATCH_BACKOFF_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    f"Batch {batch_num}/{total_batches} attempt {attempt}/{BATCH_MAX_ATTEMPTS} "
                    f"failed ({e}); retrying in {delay:.1f}s"
                )
                # Sync backoff is correct here: this runs in a worker thread
                # (asyncio.to_thread from the bulk sync), never on the loop.
                time.sleep(delay)  # noqa: TID251
        return None  # unreachable

    def prepare_product_text(self, product_data: dict) -> str:
        """See module-level prepare_product_text."""
        return prepare_product_text(product_data)


def prepare_product_text(product_data: dict) -> str:
    """
    Prepare product text for embedding generation.

    Combines title, type, vendor, variant options, tags, and description
    into a single text optimized for semantic search. Price and inventory
    are deliberately NOT included, so a price-only product update leaves
    this text — and therefore the embedding — unchanged.
    """
    import re
    parts = []

    title = (product_data.get('title') or '').strip()
    if title:
        parts.append(f"Title: {title}")

    product_type = (product_data.get('product_type') or '').strip()
    if product_type:
        parts.append(f"Type: {product_type}")

    vendor = (product_data.get('vendor') or '').strip()
    if vendor:
        parts.append(f"Brand: {vendor}")

    # Named variant options from the top-level options array — deduplicated
    # and labeled (e.g. "Color: Red, Blue, Green" / "Size: S, M, L").
    # This is more informative than iterating individual variant option1/2/3.
    for opt in product_data.get('options', []):
        name = opt.get('name', '').strip()
        values = [
            v.strip() for v in opt.get('values', [])
            if v.strip() and v.strip().lower() != 'default title'
        ]
        if name and values and name.lower() != 'title':
            parts.append(f"{name}: {', '.join(values)}")

    tags = product_data.get('tags', '')
    if tags:
        tags_list = [t.strip() for t in tags.split(',') if t.strip()]
        if tags_list:
            parts.append(f"Tags: {', '.join(tags_list)}")

    description = product_data.get('body_html', '') or product_data.get('description', '')
    if description:
        import html as html_module
        description = re.sub(r'<[^>]+>', '', description)
        description = html_module.unescape(description).strip()
        if description:
            parts.append(f"Description: {description[:1000]}")

    combined_text = "\n".join(parts)
    if len(combined_text) > 20000:
        combined_text = combined_text[:20000]

    return combined_text


# Singleton instance
_embedding_service: Optional[EmbeddingService] = None


def get_embedding_service() -> EmbeddingService:
    """
    Get or create singleton EmbeddingService instance.

    Returns:
        EmbeddingService instance
    """
    global _embedding_service
    if _embedding_service is None:
        _embedding_service = EmbeddingService()
    return _embedding_service
