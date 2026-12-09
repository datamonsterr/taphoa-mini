"""Package the two pinned edge models and the card that describes them."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

HF_REPO = "datamonsterr/taphoa-vn-recognition-models"
RELATIVE_PATH = r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*(/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)*"


def package(card_path: Path, model_dir: Path, stub: bool, only: str | None = None) -> None:
    card = json.loads(card_path.read_text(encoding="utf-8"))
    revision = card["hf_revision"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("hf_revision must be a full Hugging Face commit SHA")
    extra = card.get("extra", {})
    repo = extra.get("hf_repo", HF_REPO)
    if not re.fullmatch(RELATIVE_PATH, repo) or repo.count("/") != 1:
        raise ValueError("hf_repo must have the form owner/repository")

    if not stub:
        # Worker image build uses the mounted secret. The backend sets HF_TOKEN at runtime.
        token = (
            os.environ.get("HF_TOKEN", "") if only else
            Path("/run/secrets/HF_TOKEN").read_text(encoding="ascii")
        ).strip()
        if not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token):
            raise ValueError("HF_TOKEN must be a Hugging Face access token")

    model_dir.mkdir(parents=True, exist_ok=True)
    paths = {"models.json"}
    for role in ("detector", "embedder"):
        model = card[role]
        path = model["path"]
        remote_path = model.get("hf_path", extra.get("hf_paths", {}).get(role, path))
        if not re.fullmatch(RELATIVE_PATH, path) or not re.fullmatch(RELATIVE_PATH, remote_path):
            raise ValueError(f"{role} paths must be safe relative paths")
        checksum = model["sha256"].lower()
        if path in paths or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise ValueError(f"{role} requires a unique path and a SHA-256 digest")
        paths.add(path)
        if only is not None and only != role:
            continue
        destination = model_dir / path
        destination.parent.mkdir(parents=True, exist_ok=True)

        with NamedTemporaryFile(dir=destination.parent, delete=False) as model_file:
            temporary = Path(model_file.name)
        try:
            if stub:
                shutil.copyfile(card_path.parent / remote_path, temporary)
            else:
                # Keep the authorization header out of argv and suppress curl's URL diagnostics.
                result = subprocess.run(
                    [
                        "curl", "--disable", "--fail", "--location", "--silent",
                        "--retry", "3", "--connect-timeout", "20", "--proto", "=https",
                        "--proto-redir", "=https", "--header", "@-", "--output", str(temporary),
                        f"https://huggingface.co/{repo}/resolve/{revision}/{remote_path}",
                    ],
                    input=f"Authorization: Bearer {token}\n",
                    text=True,
                    check=False,
                    timeout=110 if only else None,
                    stderr=subprocess.DEVNULL,
                    env={key: value for key, value in os.environ.items() if key != "HF_TOKEN"},
                )
                if result.returncode:
                    raise ValueError(f"{role} Hugging Face download failed (curl exit {result.returncode})")

            with temporary.open("rb") as model_file:
                digest = hashlib.file_digest(model_file, "sha256").hexdigest()
            if digest != checksum:
                raise ValueError(f"{role} SHA-256 mismatch")
            temporary.chmod(0o644)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        print(f"Verified {role}: {path}")

    if only is None:
        shutil.copyfile(card_path, model_dir / "models.json")


if __name__ == "__main__":
    role = sys.argv[4] if len(sys.argv) > 4 else None
    if role not in (None, "detector", "embedder"):
        sys.exit("role must be detector or embedder")
    try:
        package(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] == "1", role)
    except subprocess.TimeoutExpired:
        sys.exit(f"{role} Hugging Face download timed out")
    except (KeyError, OSError, ValueError) as error:
        sys.exit(str(error))
