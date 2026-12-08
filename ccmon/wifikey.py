"""Helper for bin/ccmon-wifi: put a Wi-Fi password into a NetworkManager keyfile.

    printf '%s' "$PASS" | python3 wifikey.py /etc/NetworkManager/system-connections/x.nmconnection

The password comes on stdin, never on a command line (any process can read those).
The keyfile is root-only; NetworkManager reads it after `nmcli connection load`.
"""
import sys


def keyfile_escape(pw):
    """NetworkManager keyfile value escaping: backslash doubled, a leading space as \\s."""
    val = pw.replace("\\", "\\\\")
    return "\\s" + val[1:] if val.startswith(" ") else val


def set_psk(text, pw):
    """The keyfile text with psk= set to `pw` under [wifi-security] (added if missing).
    Any other psk= line is dropped, so the file never holds two passwords."""
    out, done = [], False
    for line in text.splitlines():
        if line.strip().startswith("psk="):
            continue
        out.append(line)
        if line.strip() == "[wifi-security]" and not done:
            out.append("psk=" + keyfile_escape(pw))
            done = True
    if not done:
        out += ["", "[wifi-security]", "psk=" + keyfile_escape(pw)]
    return "\n".join(out) + "\n"


def main():
    path = sys.argv[1]
    text = set_psk(open(path).read(), sys.stdin.read())
    with open(path, "w") as f:
        f.write(text)


if __name__ == "__main__":
    main()
