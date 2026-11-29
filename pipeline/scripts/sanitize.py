"""Agent-written text made safe to post on GitHub.

It strips @-mentions, so the text can't ping anyone, and defuses HTML comments, so it
can't carry a marker the pipeline reads (a plan key, a triage item) or hide what follows.
An @ inside a word, as in an email address, isn't a mention and is left alone.

Usage: python3 sanitize.py < text   (prints the cleaned text). Python scripts load it
from their own directory.
"""

import re
import sys

# An @ GitHub could read as a mention: any run of @ not preceded by an ASCII word character
# (so "@@user" goes in one pass, and "é@user" too). An email's @ follows a word character.
MENTION = re.compile(r"(?<!\w)@+(?=[A-Za-z0-9])", re.ASCII)


def clean(text: str) -> str:
    """The text with no mentions and no HTML comments."""
    return MENTION.sub("", text).replace("<!--", "&lt;!--")


if __name__ == "__main__":
    sys.stdout.write(clean(sys.stdin.read()))
