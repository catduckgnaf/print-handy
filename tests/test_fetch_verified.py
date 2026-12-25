"""docker/fetch-verified.sh: every checksummed download of the image build.

On 2026-12-25 eight image builds failed on the detector model with "digest
mismatch", a different digest each time, and a ninth with "invalid response
status 503". The model came from a Dockerfile ``ADD --checksum``, which has no
retry setting and, in the BuildKit of Docker 28, hashes the body of an HTTP
error without looking at the status, so an error page reads as a changed file.
These tests run the real
script with the real curl against a local server.
"""
import hashlib
import http.server
import os
import re
import shutil
import subprocess
import threading
import uuid

import pytest

from print_handy import settings

ROOT = settings.ROOT
SCRIPT = ROOT / "docker" / "fetch-verified.sh"
DOCKERFILE = (ROOT / "Dockerfile").read_text()
GOOD = b"pinned model bytes\n" * 500
SHA = hashlib.sha256(GOOD).hexdigest()

needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")


@pytest.fixture
def server():
    """Serves one scripted answer per request; the last one repeats."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            answers = self.server.answers
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            self.server.requests += 1
            body, status = GOOD, 200
            if answer == "503":
                # Unique per request, like the error pages behind the changing digests.
                body, status = f"Error 503 {uuid.uuid4()}".encode(), 503
            elif answer == "garbage":
                body = f"not the file {uuid.uuid4()}".encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:100] if answer == "cut" else body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.requests = 0
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def fetch(httpd, answers, out, sha=SHA, **env):
    httpd.answers = list(answers)
    return subprocess.run(
        ["sh", str(SCRIPT), f"http://127.0.0.1:{httpd.server_port}/model.onnx", sha, str(out)],
        capture_output=True, text=True, timeout=60,
        env={"PATH": os.environ["PATH"], "FETCH_VERIFIED_DELAY": "0", "FETCH_VERIFIED_PROTO": "http", **env})


@needs_curl
def test_a_good_download_takes_one_request(server, tmp_path):
    result = fetch(server, ["good"], tmp_path / "m")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "m").read_bytes() == GOOD
    assert server.requests == 1


@needs_curl
@pytest.mark.parametrize("bad", ["503", "garbage", "cut"])
def test_a_bad_answer_is_fetched_again(server, tmp_path, bad):
    result = fetch(server, [bad, bad, "good"], tmp_path / "m")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "m").read_bytes() == GOOD
    assert server.requests == 3
    assert "attempt 2 of 6" in result.stderr
    # The log says what arrived, so an error page no longer reads as a changed file.
    assert {"503": "HTTP status 503", "garbage": "wrong SHA256", "cut": "curl exit 18"}[bad] in result.stderr


@needs_curl
@pytest.mark.parametrize("bad", ["503", "garbage"])
def test_a_file_that_never_matches_still_fails_the_build(server, tmp_path, bad):
    result = fetch(server, [bad], tmp_path / "m")
    assert result.returncode == 1
    assert server.requests == 6
    assert "giving up" in result.stderr
    assert list(tmp_path.iterdir()) == []


@needs_curl
def test_plain_http_is_refused_by_default(server, tmp_path):
    result = fetch(server, ["good"], tmp_path / "m", FETCH_VERIFIED_PROTO="https")
    assert result.returncode == 1
    assert server.requests == 0


@pytest.mark.parametrize("sha", ["", "abc", SHA[:-1], SHA.upper(), SHA[:-1] + "g"])
def test_a_malformed_digest_is_refused_before_any_download(tmp_path, sha):
    result = subprocess.run(["sh", str(SCRIPT), "https://invalid.invalid/x", sha, str(tmp_path / "m")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
    assert "not a SHA256 digest" in result.stderr


def test_every_file_download_of_the_image_build_goes_through_the_script():
    assert not re.search(r"^ADD\s", DOCKERFILE, re.M), "ADD cannot retry; use docker/fetch-verified.sh"
    sources = {"Dockerfile": DOCKERFILE}
    for name in ("orca-prebuilt.sh", "go2rtc-prebuilt.sh"):
        sources[name] = (ROOT / "docker" / name).read_text()
    for name, text in sources.items():
        code = re.sub(r"^\s*#.*$", "", text, flags=re.M)
        assert "sh /usr/local/bin/fetch-verified \\\n" in code, name
        assert not re.search(r"\b(curl|wget)\s+-", code), f"{name} downloads without fetch-verified.sh"


def test_every_stage_that_downloads_has_the_script():
    stages = re.split(r"^(?=FROM )", DOCKERFILE, flags=re.M)[1:]
    users = [s for s in stages if re.search(r"sh /usr/local/bin/(fetch-verified|orca-prebuilt|go2rtc-prebuilt)\b", s)]
    assert len(users) == 4
    for stage in users:
        assert "COPY docker/fetch-verified.sh /usr/local/bin/fetch-verified\n" in stage, stage.splitlines()[0]
