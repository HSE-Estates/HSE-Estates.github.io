"""Send the Space's files to Hugging Face and wait for it to come up.

Run by "Publish Room Scanner Space.bat". The first run asks for a Hugging Face
access token, which is typed into this window by the person running it and
kept by the huggingface_hub library on this computer; it is never written
into any file in this folder.

    py -3 publish_space.py           sign in if needed, upload, wait
    py -3 publish_space.py --check   say who is signed in and how the Space is
"""
import os
import sys
import time
import webbrowser

from huggingface_hub import HfApi, get_token, login

SPACE = "OMD-DM/Room-Scanner"
HERE = os.path.dirname(os.path.abspath(__file__))
# README.md is deliberately left out: the Space's own README holds its
# settings (Gradio version, Python version, hardware) and must not be replaced.
FILES = ["app.py", "requirements.txt", "video_pano.py"]
TOKEN_PAGE = "https://huggingface.co/settings/tokens/new?tokenType=write"

GOOD = {"RUNNING"}
BAD = {"BUILD_ERROR", "RUNTIME_ERROR", "CONFIG_ERROR", "NO_APP_FILE"}


def signed_in_as(api):
    if not get_token():
        return None
    try:
        return api.whoami()["name"]
    except Exception:
        return None


def stage(api):
    try:
        return str(api.get_space_runtime(SPACE).stage)
    except Exception as exc:
        return "UNKNOWN (%s)" % exc


def main():
    api = HfApi()
    who = signed_in_as(api)

    if "--check" in sys.argv:
        print("Signed in as: %s" % (who or "nobody"))
        print("Space %s is: %s" % (SPACE, stage(api)))
        return 0

    if not who:
        print()
        print(" First time only: Hugging Face needs to know it is you.")
        print()
        print("  1. A web page is opening. Sign in if it asks.")
        print("  2. Give the token any name, leave the type on WRITE,")
        print("     press Create token, then press Copy.")
        print("  3. Come back to this window, RIGHT-CLICK once to paste,")
        print("     and press Enter. Nothing shows as you paste. That is normal.")
        print()
        webbrowser.open(TOKEN_PAGE)
        login(add_to_git_credential=False)
        who = signed_in_as(api)
        if not who:
            print(" That token was not accepted. Run this again and paste a new one.")
            return 1
    print(" Signed in to Hugging Face as %s." % who)

    missing = [f for f in FILES if not os.path.exists(os.path.join(HERE, f))]
    if missing:
        print(" Missing files: %s" % ", ".join(missing))
        return 1

    print(" Sending %s to %s ..." % (", ".join(FILES), SPACE))
    api.upload_folder(
        folder_path=HERE,
        repo_id=SPACE,
        repo_type="space",
        allow_patterns=FILES,
        commit_message="Room Scanner: layout models, door scale, video stitcher",
    )
    print(" Sent. The Space is now rebuilding itself. The first build downloads")
    print(" about 2 GB of models, so allow 5 to 15 minutes.")
    print()

    last = None
    deadline = time.time() + 25 * 60
    while time.time() < deadline:
        now = stage(api)
        if now != last:
            print("   %s  %s" % (time.strftime("%H:%M:%S"), now))
            last = now
        if any(g in now for g in GOOD):
            print()
            print(" The Space is running. Close the Room Scanner tab on your phone")
            print(" completely, open it again, and try a room.")
            return 0
        if any(b in now for b in BAD):
            print()
            print(" The Space did not start (%s)." % now)
            print(" Nothing is broken on your side. Tell Claude: the Space build failed.")
            return 1
        time.sleep(10)
    print()
    print(" Still building after 25 minutes. Tell Claude and it can look at why.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
