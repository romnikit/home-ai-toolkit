# Media scanner with LLM post-processing.

The approach is:

- Setup packages for media processing like ffmpeg.
- Setup Python environment with mlx-audio and ollama.
- Traverse media archive transcribing supported medias using 4B MistralAI Voxtral-mini model (4 bits quantisation).
- Grab the transcribed text from .json files and form .txt results using LLM (ollama, Qwen 2.5 7B) to separate
  text into logical paragraphs.

Expected results:
- .json files containing transcribed content / metadata for supported medias.
- .txt files per supported media file containing resulted text with some logical paragraphs recovered.

Please note, implementation aspects may change including used models.
