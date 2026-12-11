import os
import sys

# Make the add-on package importable as `jiten_sync` without installing it into Anki.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
