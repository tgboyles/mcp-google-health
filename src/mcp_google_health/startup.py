"""Start the server quickly on Cloud Run.

Cloud Run fetches each file in the image the first time it is read. Python opens about
2,000 files at startup, one after another, so most of a cold start is spent waiting.
The image build records those files, and startup reads them in parallel while Python
imports them. Keep the imports here light, because they run before that begins.
"""
import os
import sys
import threading

FILE_LIST = "/app/startup-files.txt"
THREADS = 32


def record(path=FILE_LIST):
    """Load the server and list every file that it opened."""
    opened = {}

    def hook(event, args):
        if event == "open" and isinstance(args[0], str):
            opened[os.path.abspath(args[0])] = None

    sys.addaudithook(hook)
    from .config import Config
    from .server import build_app
    import key_value.aio.stores.firestore  # noqa: F401  Used in production only.
    import uvicorn

    app = build_app(Config(
        client_id="build", client_secret="build", public_url="http://localhost:8080",
        allowed_emails=frozenset({"build@example.com"}), signing_key="x" * 32,
        encryption_key="x" * 32, token_store="memory"))
    uvicorn.Config(app).load()

    # Compiled libraries are mapped into memory by the system, not opened by Python.
    libraries = []
    if os.path.exists("/proc/self/maps"):
        with open("/proc/self/maps") as maps:
            libraries = [line.split(maxsplit=5)[5].strip() for line in maps if ".so" in line]
    files = [name for name in dict.fromkeys([*libraries, *opened])
             if os.path.isfile(name) and not name.startswith(("/proc/", "/dev/", "/sys/"))]
    with open(path, "w") as output:
        output.write("\n".join(files))
    print(f"Recorded {len(files)} startup files")


def prefetch(path=FILE_LIST):
    """Read the recorded files in background threads. Failures only cost speed."""
    try:
        with open(path) as source:
            names = iter(source.read().splitlines())
    except OSError:
        return []
    lock = threading.Lock()

    def work():
        while True:
            with lock:
                name = next(names, None)
            if name is None:
                return
            try:
                with open(name, "rb", buffering=0) as file:
                    while file.read(1 << 20):
                        pass
            except OSError:
                pass

    threads = [threading.Thread(target=work, daemon=True) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    return threads


def main():
    prefetch()
    from .server import main as serve

    serve()


if __name__ == "__main__":
    if sys.argv[1:] == ["record"]:
        record()
    else:
        main()
