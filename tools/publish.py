"""
Putting a finished file where the operator asked for it.

Writers stage their output beside the destination and rename it into place, so
a failure part way through leaves the previous file alone. The staging file
comes from mkstemp, which makes it readable by its owner only. That is right
while it is private and wrong once it is the document: a file saved with
Ctrl+S on the shop's shared folder became unreadable to every colleague.
"""
import os

# Read once at import. There is no call that only reads it, and setting it from
# a worker would change the mode of whatever another thread creates meanwhile.
_UMASK = os.umask(0o077)
os.umask(_UMASK)


def publish_staged(staged, destination):
    """Rename `staged` over `destination` with the access a document has.

    A replaced file keeps its own permissions; a new one gets what an ordinary
    save would have given it.
    """
    try:
        mode = os.stat(destination).st_mode & 0o777
    except OSError:
        mode = 0o666 & ~_UMASK
    try:
        os.chmod(staged, mode)
    except OSError:
        pass   # FAT sticks and some network mounts have no modes to set
    os.replace(staged, destination)
