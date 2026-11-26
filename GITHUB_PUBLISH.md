# Publish on GitHub

## Review before publishing

1. Use the suggested repository name, description, and topics in `GITHUB_METADATA.md`.
2. Confirm that MIT is the intended license (`LICENSE`).
3. The bundled Gerber/Excellon fixture is synthetic and contains no user's PCB. Review any example or output you add later before publishing it.
4. Run `./test_linux.sh` on Linux or the equivalent commands in `CONTRIBUTING.md`.

## Create the first commit

From the project directory:

```bash
git init
git add .
git status --short
git commit -m "Initial release"
git branch -M main
```

Create an empty GitHub repository named `gerber-film-layout`, then set the remote and push:

```bash
git remote add origin https://github.com/USERNAME/gerber-film-layout.git
git push -u origin main
```

Replace `USERNAME` with your GitHub account name. Never add a GitHub token or password to the repository.
