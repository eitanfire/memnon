"""Keep tests hermetic: no real provider keys from the shell, none from the Keychain."""
import os

os.environ["MEMNON_NO_KEYCHAIN"] = "1"
for _name in ("OPENAI_API_KEY", "HUGGING_FACE_API_KEY", "HF_TOKEN", "MEMNON_AI_PROVIDERS",
              "MEMNON_HF_CHAT_MODEL", "MEMNON_HF_JSON_MODE"):
    os.environ.pop(_name, None)
