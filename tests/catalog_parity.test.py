#!/usr/bin/env python3

import json
import os
import subprocess
import sys

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_DIR, "backend"))

from catalog import built_in_sounds, groups_with_sounds


def compare_groups(label, actual, expected):
    assert len(actual) == len(expected), f"{label}: expected {len(expected)} groups, found {len(actual)}"
    for index, expected_group in enumerate(expected):
        actual_group = actual[index]
        assert actual_group["id"] == expected_group["id"], f"{label}: group {index} id mismatch"
        assert actual_group["title"] == expected_group["title"], f"{label}: group {expected_group['id']} title mismatch"
        actual_ids = ",".join(sound["id"] for sound in actual_group["sounds"])
        expected_ids = ",".join(expected_group["sounds"])
        assert actual_ids == expected_ids, (
            f"{label}: group {expected_group['id']} sounds mismatch ({actual_ids} != {expected_ids})"
        )


def main():
    sound_dir = os.path.join(REPO_DIR, "assets", "sounds")
    with open(os.path.join(REPO_DIR, "assets", "catalog.json"), "r", encoding="utf-8") as handle:
        catalog = json.load(handle)

    built_ins = built_in_sounds(sound_dir)
    assert len(built_ins) == len(catalog["sounds"]), (
        f"backend catalog has {len(built_ins)} sounds, expected {len(catalog['sounds'])}"
    )
    for index, expected in enumerate(catalog["sounds"]):
        actual = built_ins[index]
        assert actual["id"] == expected["id"], f"backend sound {index} id mismatch ({actual['id']} != {expected['id']})"
        assert actual["title"] == expected["title"], f"backend sound {expected['id']} title mismatch"
        assert actual["type"] == expected["type"], f"backend sound {expected['id']} type mismatch"
        if expected["type"] == "file":
            assert os.path.basename(actual["path"]) == expected["file"], f"backend sound {expected['id']} file mismatch"
        else:
            assert actual["wave"] == expected["wave"], f"backend sound {expected['id']} wave mismatch"
    compare_groups("backend groups", groups_with_sounds(sound_dir), catalog["groups"])

    with open(os.path.join(REPO_DIR, "manifest.json"), "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    ui_catalog_path = os.path.join(REPO_DIR, "ui", "Catalog.js")
    ui_eval = subprocess.run(
        [
            "node",
            "-e",
            (
                'const fs = require("fs");'
                'const src = fs.readFileSync(process.argv[1], "utf8").replace(/^\\s*\\.pragma library\\s*$/m, "");'
                'const out = new Function(src + "\\nreturn { version, license, author, groups };")();'
                "console.log(JSON.stringify(out));"
            ),
            ui_catalog_path,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    ui_data = json.loads(ui_eval.stdout)
    assert ui_data["version"] == manifest["version"], f"ui version {ui_data['version']} != manifest {manifest['version']}"
    assert ui_data["license"] == manifest["license"], f"ui license {ui_data['license']} != manifest {manifest['license']}"
    assert ui_data["author"] == manifest["author"], f"ui author {ui_data['author']} != manifest {manifest['author']}"
    compare_groups("ui groups", ui_data["groups"], catalog["groups"])

    titles_by_id = {sound["id"]: sound["title"] for sound in catalog["sounds"]}
    for group in ui_data["groups"]:
        for sound in group["sounds"]:
            assert sound["id"] in titles_by_id, f"ui group {group['id']} has unknown sound {sound['id']}"
            assert sound["title"] == titles_by_id[sound["id"]], (
                f"ui sound {sound['id']} title mismatch ({sound['title']} != {titles_by_id[sound['id']]})"
            )

    print("Catalog parity test passed.")


if __name__ == "__main__":
    main()
