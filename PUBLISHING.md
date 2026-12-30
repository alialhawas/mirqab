# Publishing Mirqab

Three packages are released from this repository. Publish them in this order, because the Java and .NET
clients need the Python engine to be installable.

| Package | Registry | Name | Built from |
|---|---|---|---|
| Engine and Python library | PyPI | `mirqab` | repository root |
| .NET client | NuGet | `Mirqab.Client` | `clients/dotnet` |
| Java client | Maven Central | `io.github.alialhawas:mirqab-client` | `clients/java` |

A published version is permanent on all three registries. A version number can never be reused, and a
release cannot be replaced. Check the version in `pyproject.toml`, `src/mirqab/__init__.py`,
`clients/dotnet/src/Mirqab.Client/Mirqab.Client.csproj` and `clients/java/pom.xml` before each release.

Type tokens only in your own terminal. Never commit them.

## 1. PyPI: `mirqab`

Releases are published by `.github/workflows/publish.yml` through PyPI trusted publishing. No token is
stored anywhere.

One-time set-up:

1. Create an account at https://pypi.org and turn on two-factor authentication.
2. Account settings → Publishing → Add a new pending publisher → GitHub: project `mirqab`, owner
   `alialhawas`, repository `mirqab`, workflow `publish.yml`, environment `pypi`.
3. On GitHub: Settings → Environments → New environment `pypi`. Add yourself as a required reviewer so
   every upload waits for approval.

Each release, with the version already bumped and merged:

```
git tag v<version>
git push origin v<version>
```

The release tag must match the version in `pyproject.toml` and point to a commit on `dev`.
The verification job scans for secrets, checks the lockfile, runs lint and tests, then builds and scans
the distributions. Three more jobs run the integration tests in Docker (`integration`), the unit tests with the
lowest supported dependency versions (`lowest`), and the .NET and Java client tests (`clients`). Nothing is
published unless all four pass. Only the separate publishing job can request the PyPI identity token.
It downloads the verified distributions without checking out or running the project.

Review `PYPI.md` as the public package description. The repository README and trailer are separate.
Inspect both archives before tagging. With GitHub branch protection available, require the
`verify`, `integration`, `lowest` and `clients` checks on `dev`, disallow force pushes and deletions, and enable secret scanning and push protection.

### Uploading from a terminal instead

Create an API token under Account settings → API tokens. Before the first upload the scope must be
"Entire account", because the project does not exist yet; afterwards use a token scoped to `mirqab`.

```
cd /path/to/mirqab
uv run pytest -q
rm -rf dist
uv build
uvx twine check dist/*
read -s "UV_PUBLISH_TOKEN?PyPI token: " && export UV_PUBLISH_TOKEN
uv publish
unset UV_PUBLISH_TOKEN
```

Check it:

```
uvx mirqab@latest version
```

To rehearse first, create a separate account and token at https://test.pypi.org and run
`uv publish --publish-url https://test.pypi.org/legacy/`.

## 2. NuGet: `Mirqab.Client`

One-time set-up:

1. Sign in at https://www.nuget.org with a Microsoft account.
2. Your user name → API Keys → Create. Scope: "Push new packages and package versions". Glob pattern:
   `Mirqab.*`.

Each release:

```
cd /path/to/mirqab
dotnet test clients/dotnet/Mirqab.Client.sln
dotnet pack clients/dotnet/src/Mirqab.Client/Mirqab.Client.csproj -c Release
read -s "NUGET_API_KEY?NuGet API key: "
dotnet nuget push clients/dotnet/artifacts/Mirqab.Client.<version>.nupkg \
  --api-key "$NUGET_API_KEY" --source https://api.nuget.org/v3/index.json
unset NUGET_API_KEY
```

NuGet validates and indexes the package for some minutes before it is listed. A package cannot be deleted,
only unlisted.

## 3. Maven Central: `io.github.alialhawas:mirqab-client`

One-time set-up:

1. Sign in at https://central.sonatype.com with the GitHub account `alialhawas`. Signing in with GitHub
   verifies the namespace `io.github.alialhawas`. Check it under Publish → Namespaces.
2. Account → Generate User Token. Put the generated user name and password in `~/.m2/settings.xml`:

   ```xml
   <settings>
     <servers>
       <server>
         <id>central</id>
         <username>TOKEN-USER-NAME</username>
         <password>TOKEN-PASSWORD</password>
       </server>
     </servers>
   </settings>
   ```

3. Create a signing key and publish its public half:

   ```
   gpg --full-generate-key
   gpg --list-keys --keyid-format long
   gpg --keyserver keyserver.ubuntu.com --send-keys <KEY ID>
   ```

Each release:

```
cd /path/to/mirqab/clients/java
export JAVA_HOME=$(/usr/libexec/java_home -v 17+)
./mvnw -Prelease -Dgpg.skip=true verify
read -s "MAVEN_GPG_PASSPHRASE?GPG passphrase: " && export MAVEN_GPG_PASSPHRASE
./mvnw -Prelease deploy
unset MAVEN_GPG_PASSPHRASE
```

`deploy` uploads the signed bundle but does not release it. Open
https://central.sonatype.com/publishing/deployments, wait for the deployment to show "Validated", then
press Publish (or Drop to cancel). It appears on Maven Central some minutes later.

## Before the first public release

- The package pages link to https://github.com/alialhawas/mirqab. While the repository is private those
  links do not open, and PyPI shows the standalone package description.
- The source archive on PyPI contains the source code, so publishing the Python package makes the code
  public whatever the repository's visibility is.
