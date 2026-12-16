# Podcasts scanner.

The approach is:
- Setup packages for media processing like ffmpeg.
- Setup Python environment with mlx-audio under ~/.pyenv/envs/...
- Transcribe relevant media files (into .json).
- Grab the transcribed text from .json files and form .txt emitting one line per each extracted sentence
  so later things like knowledge base can be built.

Expected results:
- .json files containing transcribed content / metadata for supported medias.
- .txt files on the podcast episodes, one line per sentence.

Please note, implementation aspects may change including used models.
