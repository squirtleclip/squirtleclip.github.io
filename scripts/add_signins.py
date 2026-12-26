"""Cloud only: adds an extra channel's sign-ins from the IRIS_TOKENS secret to tokens.json, if they are not there yet.
Never changes an entry that exists, and prints names only."""
import json
import os
import pathlib

ALLOWED = ("iris_meta", "iris_tiktok", "rue_meta", "rue_tiktok", "nyh_meta", "nyh_tiktok")


def main():
    text = os.environ.get("IRIS_TOKENS", "").strip()
    if not text:
        print("no new sign-ins")
        return
    f = pathlib.Path.home() / ".squirtle-dashboard" / "tokens.json"
    try:
        new, tok = json.loads(text), json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        raise SystemExit("could not read the sign-ins") from None
    added = [k for k in ALLOWED if isinstance(new.get(k), dict) and new[k] and k not in tok]
    for k in added:
        tok[k] = new[k]
    if added:
        tmp = f.with_name("tokens.json.tmp")
        tmp.write_text(json.dumps(tok, indent=1), encoding="utf-8")
        os.replace(tmp, f)
    print("added:", ", ".join(added) or "nothing (already there)")


if __name__ == "__main__":
    main()
