
# Media archive processing pipeline.

    This folder is the root for the set of components that can form multi-stage media archive processing pipeline.
    Folder itself contains few environment setup scripts. They are intended to setup Python virtual environment and
    install tools relevant to some implementation of the processing pipeline.

        setup-env-whisper-mlx.sh

            Historically the basic script intended to setup whisper-mlx based media processing with the optional ollama
            instlltion intended for the later stage processing (like summary).

        setup-env-mlx-audio.sh

            mlx-audio - based environment setup. Stage 1 is currently relying on MistralAI model giving really
            good media transcribation. Ollama is commented out but appropriate code is present so ollama-based processing
            on stage 2 requires only 2 lines to be uncommented.

       These script created environments under ~/.pyenv/envs/* so they can be reused.
