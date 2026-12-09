"""Zajednicke postavke testova: rag/ na putanji, bez .env utjecaja na provider."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
