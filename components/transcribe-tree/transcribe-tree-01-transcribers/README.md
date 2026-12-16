
# Media achive processing, transcribation.

    Media archive processing starts from the transcribation step where supported medias
    are scanned and content of the appropriate audio tracks is extracted as JSON
    indicating conten through top level .text field. This way content can be served
    for any further processing including knowledge bases or summaries creation.

    In case of some medias hving no audio content, transcribation step can be stubbed
    with the provided empty .json file. JSON files should be named exactly the sam as media with
    only extension being different.

## whisper-mlx based media scanner / transcriber.

    The following script scans referred folder (by default .) and performs
    transcribation for supported media formats into appropriate .json structure.
    Check appropriate environment setup script for the needed tools setup
    (Python environment with whisper-mlx, ollama for content post-processing.

    Approach can use either Whisper V3 large (2B parameters)  or Whisper V3 turbo (0.8B parameters) model.

        ./transcribe-tree-01-whisper-mlx.py [starting directory]

## Media scanner / transciber based on mlx-audio.

    Alternative media scanner approach based on mlx-audio and MistralAI
    Voxtral-Mini model (4B parameters). Despite model initially was created for realtime transcribation,
    it was found pretty useful for batch works having 2.4 seconds audio delay.

        ./ transcribe-tree-01-whisper-mlx.py

    Several model variants (4 bits, 6 bits, 6 bits quantization) were used with success, 6-bits variant
    was established as default option but you may try different combination. Model references are in the code
    while commented out. Also I saved prototype code where two Whisper V3 models were used - just uncomment
    needed model from the list and comment out others.
