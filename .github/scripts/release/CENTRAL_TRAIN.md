# The Maven Central uploads of 2027

Two trains (owner, 2026-12-26). In January packpack, toolchain and python-multiplatform went to Maven Central. The Compose forks
follow once everything else is finished; until then whoever needs a new version of them publishes it to `mavenLocal` (owner,
2027-01-02: "컴포즈 올리는건 모든게 다 완성된 이후에 할거니까 그 사이에는 그냥 메이븐 로컬로 써."). The script makes no tag for them
while its `COMPOSE_DAY` is not set. They must never use up the monthly limit of
the other three. `central_train.py` in this directory does the steps. It needs `gh`, logged in as an account that may write to
the repositories, and `curl`.

| Train | Step | Repository | Version | Tag | Tagged branch | Files | MB |
|---|---|---|---|---|---|---|---|
| January | `packpack` | pypackpack | 1.0.1 | `packpack-v1.0.1` | `main` | 20 | 1.1 |
| January | `toolchain` | toolchain | 1.0.1 | `v1.0.1` | `main` | 24 | 0.6 |
| January | `pmp` | python-multiplatform | 3.15.0-1 | `v3.15.0-1` | `main` | 524 | 59.3 |
| Compose | `core` | compose-multiplatform-core-extended | 1.13.0-ext.1 | `v1.13.0-ext.1` | `extended` | 10,396 | 290 |
| Compose | `plugin` | compose-multiplatform-extended | 1.13.0-ext.1 | `v1.13.0-ext.1` | `extended` | 88 | 5.4 |

Files and sizes were counted in the bundles of the dry runs; for the first three, without the checksums Central does not
require. `pmp` is the bundle of run 52048880782 on cb6e447f, the first without `libpython` in the desktop jar (#733; it was
96 MB with it). `core` has tvOS and watchOS for the first time (core-extended#434: 20 components, 480 files) and the design systems
for Windows.

**The monthly limit.** Sonatype sets it where the top 10 % of publishers begin; the table on its
[limits page](https://central.sonatype.org/publish/maven-central-publishing-limits/) gives 1,167 files, 78 MB and 7 releases a
month for an organisation. The Usage Center has the numbers in force. Above them new releases are refused once a grace period
has ended. The January train has to fit into them as a whole, and does by the
table: 568 files, 61.0 MB and 3 releases. `core` cannot: it needs a raised limit, asked of
<central-support@sonatype.com>.

**Order.** toolchain needs packpack on Central, and its workflow refuses to upload without it. The small uploads go first, so
that a limit reached by a larger one leaves them published. A project cannot use toolchain before `pmp` is there too. The
Compose plugin names the core libraries.

**python-multiplatform does not wait for the forks.** Its Compose module names the runtime, runtime-saveable and ui of
`1.13.0-rc01-ext.2`. They and everything of ours they lead to, 105 coordinates, are on Central (checked on 2026-12-26).

## Before January

- [ ] The three bundles together (568 files, 61.0 MB) are inside the limit the Usage Center shows. They are inside the one on the
      limits page.
- [ ] Version pull requests merged together: pypackpack #216, python-multiplatform #725, toolchain #200, Gemstone #312.
- [ ] Their dry runs passed: `publish-maven.yml`, `maven-central.yml`, `publish-gradle-plugin.yml` (after #216).
- [ ] The release pull requests to `main` merged in pypackpack, python-multiplatform and toolchain (`main` is locked: with
      `gh pr merge --admin`).
- [ ] `python3 test_central_train.py` passes, and `central_train.py run <step>` prints no `BLOCKED` line but the date's, and
      for `toolchain` the step it waits for.

## Before the Compose train

- [ ] The monthly limit is raised for `org.thisisthepy`.
- [ ] core-extended: `ci/fork-train-25-base-1.13.0` merged into `extended` with one pull request and a merge commit. It holds
      #455 and #413 with their conflict resolved, and it is the tree CI ran on; #413 by itself conflicts with the train.
- [ ] From that merge until the tag nothing else is merged into `extended`: the script tags its head, whatever that is.
- [ ] The plugin fork's version pull request (#102) merged after it, also with a merge commit. #103 is not part of this upload.
- [ ] A dry run of `extended-publish.yml` passed in both Compose forks. core's is part of its full CI (`extended_publish`), and
      its bundle has the tvOS and watchOS components.
- [ ] `central_train.py run <step>` prints no `BLOCKED` line but the date's, and for `plugin` the step it waits for.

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
- **`core` and `plugin` are refused until the owner names their day.** With `--execute` they need `--compose` too, and the
  script makes their tags only from `COMPOSE_DAY` on, which a pull request sets.
- **`core` and `plugin` wait for an approval.** Their environment `maven-central` has a required reviewer. The script prints
  `WAITING FOR APPROVAL` with the link once the bundle is built; the team leader approves it there (the owner allowed that).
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
| `toolchain` | packpack | `toolchain` and `pmp` |
| `pmp` | packpack and toolchain, which wait for `pmp` | `pmp` |
| `core` | the python-multiplatform line, complete | both Compose forks, until the limit is raised or resets |
| `plugin` | everything but the Compose plugin | `plugin` |

A published version cannot be changed or removed. A mistake found after publishing gets a new version.

## Afterwards

- Take the "not published yet" notes out of the READMEs of python-multiplatform, toolchain and pypackpack.
- Replace the `mavenLocal` builds in CI (the `compose-plugins-local` action, and Gemstone's `thisisthepy-maven-local`) by
  Maven Central, in a pull request per repository.
