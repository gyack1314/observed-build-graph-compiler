"""核对供本地试验使用的源文档和数据。"""
import argparse
import hashlib
import json
from pathlib import Path


def inspect(root):
    root = root.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    for name, expected in sorted(manifest["files"].items()):
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"资料目录之外的引用：{name}")
        content = path.read_text(encoding="utf-8")
        if hashlib.sha256(content.encode("utf-8")).hexdigest() != expected:
            raise ValueError(f"内容不匹配：{name}")
        if path.suffix == ".json":
            json.loads(content)
        yield name


def main():
    parser = argparse.ArgumentParser(description="检查本地工程资料")
    parser.add_argument("root", type=Path, help="带清单的资料目录")
    for item in inspect(parser.parse_args().root):
        print(item)


if __name__ == "__main__":
    main()
