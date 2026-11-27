# Publish and release on GitHub

## Before publishing the repository

1. Create a **public** repository named `gerber-film-layout` (or use your chosen name) and copy the description/topics from `GITHUB_METADATA.md`.
2. Confirm that MIT licensing is intended. The application license is in `LICENSE`; bundled third-party notices are in `THIRD_PARTY_NOTICES.md` and `third_party/`.
3. Review `README.md`, `INSTALL.md`, `CONTRIBUTING.md`, and `CHANGELOG.md` for accuracy.
4. Run the platform checks:

   ```bash
   ./test_linux.sh
   ```

   On Windows, run `test_windows.bat`. CI also checks Windows and Linux on Python 3.10, 3.12, and 3.13.
5. Create and verify the clean source archive:

   ```bash
   python3 package_release.py
   ```

   The resulting ZIP is written to `dist/gerber-film-layout-v1.4.34.zip`. It includes the source, fixture, GitHub templates, documentation, and bundled drag-and-drop files while excluding local caches/build outputs.

## First push

From the project directory:

```bash
git init
git add .
git status --short
git commit -m "Initial release"
git branch -M main
```

Create the empty GitHub repository, then set the remote and push:

```bash
git remote add origin https://github.com/USERNAME/gerber-film-layout.git
git push -u origin main
```

Replace `USERNAME` with your GitHub account name. Never add a GitHub token or password to the repository.

## Publish a versioned release

1. Update `VERSION.txt`, `CHANGELOG.md`, and any relevant installation or feature documentation.
2. Run tests and build the source archive. Check that its name uses the version shown in `VERSION.txt`.
3. Commit the release changes and create a matching tag, for example:

   ```bash
   git add -A
   git commit -m "Release 1.4.34"
   git tag -a v1.4.34 -m "Gerber Film Layout 1.4.34"
   git push origin main --tags
   ```

4. On GitHub, open **Releases → Draft a new release**, choose the `v1.4.34` tag, use the matching `CHANGELOG.md` section as the release description, and attach `dist/gerber-film-layout-v1.4.34.zip`.
5. If publishing a Windows executable, build it using `build_windows_exe.bat`, test it on a clean Windows account, and attach it separately. The source ZIP and EXE are separate release assets.
