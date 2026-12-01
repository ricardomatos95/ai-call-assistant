"""Turn a clean voice sample into a fast-loading Pocket-TTS voice state, and test it.

    python scripts/export_voice.py ~/projects/pocket-tts/my_voice.wav
    -> voices/my_voice_pt.safetensors  +  voices/my_voice_pt_test.wav (a Portuguese test sentence)
    python scripts/export_voice.py voices/sample_it.wav --language italian
    -> voices/my_voice_it.safetensors  +  voices/my_voice_it_test.wav

Tip: 10-30 s of clean speech, no music or room echo. Quality of the sample is reproduced.
"""

import argparse
import json
import os
from pathlib import Path

import scipy.io.wavfile
from dotenv import load_dotenv
from pocket_tts import TTSModel, export_model_state

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # OWNER_NAME for the test sentence
TEST_SENTENCES = {
    "portuguese": "Bom dia, sou um assistente automático a ligar em nome de {owner}. "
    "Queria marcar uma consulta para quinta-feira, dia doze, às cinco da tarde.",
    "italian": "Buongiorno, sono un assistente automatico e chiamo per conto di {owner}. "
    "Vorrei prenotare un appuntamento per giovedì dodici, alle cinque del pomeriggio.",
    "english": "Hello, I'm an automated assistant calling on behalf of {owner}. "
    "I'd like to book an appointment for Thursday the twelfth at five pm.",
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("wav", help="your voice sample (.wav/.mp3)")
    ap.add_argument("--language", default="portuguese",
                    help="portuguese | portuguese_24l | italian | italian_24l | english ...")
    ap.add_argument("--name", help="default: my_voice_<lang>, e.g. my_voice_it")
    args = ap.parse_args()
    base_lang = args.language.split("_")[0]
    if not args.name:
        args.name = f"my_voice_{base_lang[:2]}"

    model = TTSModel.load_model(language=args.language)
    if not getattr(model, "has_voice_cloning", True):
        raise SystemExit(
            "\nVoice cloning weights are not available (Pocket-TTS fell back to the no-cloning model).\n"
            "  1. Open https://huggingface.co/kyutai/pocket-tts and accept the terms (free HF account).\n"
            "  2. Log in on this Mac:  hf auth login   (or: huggingface-cli login), paste a read token.\n"
            "  3. Run this script again.\n"
        )
    state = model.get_state_for_audio_prompt(args.wav)
    out = ROOT / "voices" / f"{args.name}.safetensors"
    out.parent.mkdir(exist_ok=True)
    export_model_state(state, str(out))
    # The voice state only works with the model that produced it; the bot reads this sidecar.
    out.with_suffix(".json").write_text(json.dumps({"language": args.language, "source": str(args.wav)}, indent=2))
    print(f"Saved voice state -> {out}  (model: {args.language})")

    fast = model.get_state_for_audio_prompt(str(out))
    owner = os.getenv("OWNER_NAME", "").strip() or "Alex Rossi"
    audio = model.generate_audio(fast, TEST_SENTENCES.get(base_lang, TEST_SENTENCES["english"]).format(owner=owner))
    test = ROOT / "voices" / f"{args.name}_test.wav"
    scipy.io.wavfile.write(test, model.sample_rate, audio.numpy())
    print(f"Test sentence     -> {test}  (listen: does it sound like you, with the right accent?)")


if __name__ == "__main__":
    main()
