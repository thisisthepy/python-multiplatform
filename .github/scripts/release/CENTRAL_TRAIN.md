# The Maven Central upload of 2027-01-01

Five uploads in this order, each after the one before is on Maven Central. `central_train.py` in this directory
does the steps. It needs `gh`, logged in as an account that may write to all five repositories, and `curl`.

| Step | Repository | Version | Tag | Tagged branch | Files |
|---|---|---|---|---|---|
| `packpack` | pypackpack | 1.0.1 | `packpack-v1.0.1` | `main` | 50 |
| `pmp` | python-multiplatform | 3.15.0-1 | `v3.15.0-1` | `main` | about 1,425 |
| `toolchain` | toolchain | 1.0.1 | `v1.0.1` | `main` | about 50 |
| `core` | compose-multiplatform-core-extended | 1.13.0-ext.1 | `v1.13.0-ext.1` | `extended` | about 8,900 |
| `plugin` | compose-multiplatform-extended | 1.13.0-ext.1 | `v1.13.0-ext.1` | `extended` | about 88 |

The file counts are from dry runs. packpack's is final; the others are to be replaced by their last dry run.

**Order.** toolchain needs packpack on Central, and its workflow refuses to upload without it. The Compose plugin names the
core libraries. The small uploads go first, so that a limit reached during `core` leaves the first three published.

## Before the day

- [ ] Version pull requests merged together: pypackpack #216, python-multiplatform #725, toolchain #200, Gemstone #312.
- [ ] Their dry runs passed: `publish-maven.yml`, `maven-central.yml`, `publish-gradle-plugin.yml` (after #216).
- [ ] The release pull requests to `main` merged in pypackpack, python-multiplatform and toolchain.
- [ ] core-extended #455 and #413 merged into `extended`, and the plugin fork's version pull request after them.
      The merge that is tagged has to be a merge commit, and nothing may be merged after it before the tag.
- [ ] A dry run of `extended-publish.yml` passed in both Compose forks.
- [ ] `python3 test_central_train.py` passes, and `central_train.py run <step>` prints no `BLOCKED` line but the date's, and
      for `toolchain` and `plugin` the step they wait for.

## The day

The limit is expected to reset at 2027-01-01 00:00 UTC (09:00 in Korea). That hour is an assumption: the Portal names
only the day. Look at <https://central.sonatype.com/publishing/usage?org=thisisthepy> first (needs the owner's login). The
script makes no tag before that time.

For each step, in the order of the table:

```bash
python3 central_train.py status                  # versions, tags and what Central has
python3 central_train.py run packpack            # prints what it would do, and what blocks it
python3 central_train.py run packpack --execute  # makes the tag, follows the run, waits for the files on repo1
```

`run --execute` makes the tag with
`gh api repos/<repo>/git/refs -f ref=refs/tags/<tag> -f sha=<head of the branch>`. It returns 0 once every file is
on `repo1.maven.org`. If the terminal is closed meanwhile, `watch <step> --execute` and then `verify <step>` go on from there.

- **`pmp` starts more than the upload.** The tag also starts `desktop-release.yml` and `stubs.yml`, which attach files to the
  GitHub release. The script does not follow them. They do not touch Maven Central.
- **`core` and `plugin` wait for an approval.** Their environment `maven-central` has a required reviewer. The script prints
  `WAITING FOR APPROVAL` with the link once the bundle is built.
- **`core` starts two runs.** A pushed tag starts the workflow as `USER_MANAGED`, which would wait for someone to press Publish in
  the Portal. The script cancels that run at once and starts one as `AUTOMATIC`.

## Checking that it arrived

`python3 central_train.py verify <step>` reads each coordinate's POM and Gradle module from `repo1.maven.org`, compares
them with their `.sha1`, follows the module to every target, and checks that each file is there with the size the module names.
Files take up to about 30 minutes to appear. By hand, for one file:

```bash
curl -fsSI https://repo1.maven.org/maven2/org/thisisthepy/python/multiplatform/packpack/1.0.1/packpack-1.0.1.pom
```

## When no macOS runner is free

GitHub cancels a job that got no runner within 15 minutes ("The job was not acquired by Runner of type hosted"). `run --execute`
and `watch <step> --execute` start such a job again, up to 8 times, and only when every job that failed is of this kind. By hand:

```bash
gh run rerun <run id> -R <repo> --failed
```

Use it only while the upload job has not run. The tag stays; it is not made again.

## When Central's limit stops it

What the Portal answers to an `AUTOMATIC` upload over the limit is not known: in December the bundle was validated and
publishing it was refused. Either way the upload job fails, or gives up after an hour, and the script stops with
`THE UPLOAD FAILED`.

1. Stop the whole train. Start no further step, whichever one it was.
2. Do not start the upload job again. The bundle may be in the Portal already, and a second run makes a second deployment.
3. Look at <https://central.sonatype.com/publishing/deployments>. If the deployment is there and `VALIDATED`, publish that one
   when the limit allows it, then run `verify`. If it is `FAILED` or not there, `gh run rerun <run id> --failed` is right once the
   limit allows it.
4. Keep the tag. The version is not used up, because nothing was published.

| Stopped at | What consumers have | What waits |
|---|---|---|
| `packpack` | nothing new | everything; try again an hour later, the reset hour is an assumption |
| `pmp` | packpack | `pmp`, `toolchain` and both Compose forks |
| `toolchain` | packpack and python-multiplatform | `toolchain` and both Compose forks |
| `core` | the python-multiplatform line, complete | both Compose forks, until the limit is raised or resets |
| `plugin` | everything but the Compose plugin | `plugin` |

A published version cannot be changed or removed. A mistake found after publishing gets a new version.

## Afterwards

- Take the "not published yet" notes out of the READMEs of python-multiplatform, toolchain and pypackpack.
- Replace the `mavenLocal` builds in CI (the `compose-plugins-local` action, and Gemstone's `thisisthepy-maven-local`) by
  Maven Central, in a pull request per repository.
