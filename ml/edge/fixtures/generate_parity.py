"""Regenerate committed parity references with python -m ml.edge.fixtures.generate_parity."""

from pathlib import Path

from PIL import Image

from ml.gate.edge_gate import EdgeModel, load_card, prepare_models, sha256_file, write_parity

HERE = Path(__file__).resolve().parent
MODELS = HERE.parents[2] / "apps/backend/crates/recognition/tests/fixtures"


def main():
    path = MODELS / "edge-models.json"
    card = load_card(path)
    models = prepare_models(card, MODELS, MODELS, download=False)
    detector = EdgeModel(models["detector"], card["detector"], detector=True)
    embedder = EdgeModel(models["embedder"], card["embedder"], detector=False)
    scene = Image.new("RGB", (80, 40), "red")
    scene.paste("lime", (40, 0, 80, 40))
    # Include an asymmetric textured crop as well as the two solid regions.
    for y in range(7, 24):
        for x in range(42, 74):
            scene.putpixel((x, y), (x * 3, 255 - y * 6, (x + y) * 2))
    items = [{"bbox": box} for box in ([0, 0, 30, 18], [46, 10, 72, 23], [76, 9, 80, 38])]
    write_parity(HERE / "parity.json", sha256_file(path), embedder, [
        (scene, detector.detect(scene), items),
    ])


if __name__ == "__main__":
    main()
