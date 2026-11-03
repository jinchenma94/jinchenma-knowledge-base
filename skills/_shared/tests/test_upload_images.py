from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/upload-images.sh"


class UploadImagesFallbackTests(unittest.TestCase):
    def test_picgo_failure_preserves_local_image_and_returns_vault_link(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            root = Path(temp_name)
            vault = root / "vault"
            vault.mkdir()
            image = root / "original image.png"
            image.write_bytes(b"not-a-real-png-but-lossless-for-this-test")
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_curl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:{environment['PATH']}"

            process = subprocess.run(
                ["bash", str(SCRIPT), "--vault-root", str(vault), "附件", str(image)],
                text=True,
                capture_output=True,
                check=False,
                env=environment,
            )

            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertIn("![[90-多媒体资源/图片/原始资料/", process.stdout)
            self.assertIn("|附件]]", process.stdout)
            self.assertIn("已保存本地附件", process.stderr)
            copies = list((vault / "90-多媒体资源/图片/原始资料").iterdir())
            self.assertEqual(len(copies), 1)
            self.assertEqual(copies[0].read_bytes(), image.read_bytes())


if __name__ == "__main__":
    unittest.main()
