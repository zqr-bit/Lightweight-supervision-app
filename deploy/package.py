"""Build a clean Linux package without local settings, fixtures or credentials."""
from pathlib import Path
import tarfile

root = Path(__file__).resolve().parents[1]
target = root / "dist" / "duban-postgresql.tar.gz"
target.parent.mkdir(exist_ok=True)
files = [root / "deploy" / n for n in ("install.sh", "runtime.txt", "README.md")]
files.extend((root / "deploy").glob("duban*.service"))
files.extend((root / "deploy").glob("duban*.timer"))
files.extend((root / "app").glob("*.py"))
files.append(root / "app/postgres.sql")
files.append(root / "app/schema.sql")
for folder in ("static", "templates"):
    files.extend(f for f in (root / "app" / folder).rglob("*") if f.is_file())
with tarfile.open(target, "w:gz") as archive:
    for f in sorted(files):
        if f.is_symlink() or not f.resolve().is_relative_to(root) or f.name.startswith("."):
            raise ValueError(f)
        archive.add(f, arcname=f.relative_to(root).as_posix(), recursive=False)
print(target)
