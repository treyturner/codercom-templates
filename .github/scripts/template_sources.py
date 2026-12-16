import argparse
import os
import stat
import tarfile
from pathlib import Path, PurePosixPath


def candidate_files(root, directory):
    for path in directory.iterdir():
        name = path.relative_to(root).as_posix()
        # Match the Coder CLI's directory upload exclusions. Keep tfvars in
        # the comparison because the CLI can use them outside the archive.
        hidden = (name.startswith(".") or path.name.startswith(".")) and path.name != ".terraform.lock.hcl"
        if hidden or ".tfstate" in name:
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from candidate_files(root, path)
        elif stat.S_ISLNK(mode):
            yield name, ("link", os.readlink(path))
        elif stat.S_ISREG(mode):
            yield name, ("file", mode & 0o111, path.read_bytes())
        else:
            raise ValueError(f"unsupported source entry: {name}")


def active_files(archive_path):
    files = {}
    with tarfile.open(archive_path) as archive:
        for member in archive:
            if member.isdir():
                continue
            path = PurePosixPath(member.name)
            name = path.as_posix()
            if path.is_absolute() or ".." in path.parts or name == "." or name in files:
                raise ValueError(f"invalid archive entry: {member.name}")
            if member.issym():
                files[name] = ("link", member.linkname)
            elif member.isfile():
                with archive.extractfile(member) as content:
                    files[name] = ("file", member.mode & 0o111, content.read())
            else:
                raise ValueError(f"unsupported archive entry: {member.name}")
    return files


def source_matches_active(source, archive):
    return dict(candidate_files(source, source)) == active_files(archive)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compare local Coder template source with an active source archive")
    parser.add_argument("source", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    print("same" if source_matches_active(args.source, args.archive) else "different")
