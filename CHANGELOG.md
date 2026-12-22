# CHANGELOG


## v0.13.1 (2026-12-22)

### Bug Fixes

- **pr-review**: Do not report SOURCE_KEY as missing when GitHub withholds secrets
  ([#26](https://github.com/Krande/deputy/pull/26),
  [`74aa4ea`](https://github.com/Krande/deputy/commit/74aa4ea758ea3200d36dbd1f31241c5f1edeb188))


## v0.13.0 (2026-12-16)

### Features

- **release-watch**: Groups, follows, availability gates, run commands and --json
  ([#25](https://github.com/Krande/deputy/pull/25),
  [`aaaccda`](https://github.com/Krande/deputy/commit/aaaccda907e2efc516e91be8bbb5c4979a92fbe5))


## v0.12.0 (2026-12-03)

### Features

- Run pr-review on pull_request and tag-on-merge on push
  ([#24](https://github.com/Krande/deputy/pull/24),
  [`2bc3ed0`](https://github.com/Krande/deputy/commit/2bc3ed0fddf2553e1a4baeee45578f53e17b1ef3))


## v0.11.0 (2026-12-01)

### Features

- **release**: Python-semantic-release 10.7.0, for :tf version_variables
  ([#23](https://github.com/Krande/deputy/pull/23),
  [`4805a97`](https://github.com/Krande/deputy/commit/4805a978ee555a086e34af150c99bdfc5edda3cc))


## v0.10.0 (2026-11-10)

### Features

- **release**: Release several packages from one repo ([[release.packages]])
  ([#22](https://github.com/Krande/deputy/pull/22),
  [`e8933e8`](https://github.com/Krande/deputy/commit/e8933e8f6657dd5edb4f16a8dfac276ed62052de))


## v0.9.0 (2026-09-18)

### Chores

- **docs**: Pin the README install examples to v0.8.1
  ([#19](https://github.com/Krande/deputy/pull/19),
  [`63c6c4b`](https://github.com/Krande/deputy/commit/63c6c4bf0c1d64e6952cc6a40c6e111f4e318df4))

### Features

- **action**: Run deputy from a composite action, so the ref is the pin
  ([#21](https://github.com/Krande/deputy/pull/21),
  [`d159dcc`](https://github.com/Krande/deputy/commit/d159dccb2a9cd592dcd1ec9b20437d29b4dc39ff))


## v0.8.1 (2026-09-16)

### Bug Fixes

- **pr-review**: Report a release-auto PR with nothing releasable as a skip
  ([#20](https://github.com/Krande/deputy/pull/20),
  [`a6f805a`](https://github.com/Krande/deputy/commit/a6f805abc5c6afd737a915a4b634a28c0bbfc439))


## v0.8.0 (2026-09-16)

### Bug Fixes

- **release-watch**: Branch each target from base, not the previous target
  ([#17](https://github.com/Krande/deputy/pull/17),
  [`bee9f55`](https://github.com/Krande/deputy/commit/bee9f55b146269882f61980f55c2c93583a3ba9e))

### Features

- **labels**: Default an unlabelled PR to release-auto
  ([#18](https://github.com/Krande/deputy/pull/18),
  [`84ed676`](https://github.com/Krande/deputy/commit/84ed676fe30aa96e18a5153576e36fb8c5c0053d))


## v0.7.0 (2026-09-15)

### Features

- **release-watch**: Image targets that set full refs, and Forgejo consumers
  ([#16](https://github.com/Krande/deputy/pull/16),
  [`7446b69`](https://github.com/Krande/deputy/commit/7446b694a9fe4f348144e402a64c7ac4b256b486))


## v0.6.0 (2026-09-15)

### Features

- **release-watch**: Bump one pin across several files in a single PR
  ([#15](https://github.com/Krande/deputy/pull/15),
  [`095168e`](https://github.com/Krande/deputy/commit/095168ee5b1bd71c7642d8ba893a3a0cfa2b6aaa))


## v0.5.6 (2026-09-04)

### Bug Fixes

- Ensure_label/remove_label caught an exception _request never raises
  ([#14](https://github.com/Krande/deputy/pull/14),
  [`dabac68`](https://github.com/Krande/deputy/commit/dabac68d1a3d805884bea598e0d10ead6a1f2ccd))


## v0.5.5 (2026-08-30)

### Bug Fixes

- **release-watch**: A rejected push must stop the run, not become a 422
  ([#13](https://github.com/Krande/deputy/pull/13),
  [`5569650`](https://github.com/Krande/deputy/commit/5569650edb4265401c86de3f72b0b2caf26ca2fc))


## v0.5.4 (2026-08-27)

### Bug Fixes

- Read PR labels from the API, not the event payload
  ([#12](https://github.com/Krande/deputy/pull/12),
  [`f2c7990`](https://github.com/Krande/deputy/commit/f2c7990d497ee32d6d1314ee889ef6d9ded221df))


## v0.5.3 (2026-08-26)

### Bug Fixes

- **labels**: Let an explicit release label supersede deputy's default
  ([#11](https://github.com/Krande/deputy/pull/11),
  [`441258b`](https://github.com/Krande/deputy/commit/441258b68ba064d98bbd238a7bfd872ec39237e5))


## v0.5.2 (2026-08-25)

### Bug Fixes

- Pin gitpython below 3.1.60 ([#10](https://github.com/Krande/deputy/pull/10),
  [`06e6a93`](https://github.com/Krande/deputy/commit/06e6a93d312ffabad22a6f6db4a0a924b3c6b320))


## v0.5.1 (2026-08-22)

### Bug Fixes

- **gitops**: Match the file's list indentation instead of imposing one
  ([`3151d6b`](https://github.com/Krande/deputy/commit/3151d6b71507acacec9830ca2db83111d58385d5))

- **tests**: Make the zip strictness explicit in the indent helper
  ([`e6158f0`](https://github.com/Krande/deputy/commit/e6158f0d3face851cdc9b3a2dd47d6dc0dbff2dd))


## v0.5.0 (2026-08-22)

### Features

- Add version_json — a JSON-aware bump for npm lockfiles
  ([`566a8b6`](https://github.com/Krande/deputy/commit/566a8b64d9624001dffc7ee8207e9ec97a63c75d))


## v0.4.0 (2026-08-21)

### Features

- Make the default release label configurable
  ([`0a3e29e`](https://github.com/Krande/deputy/commit/0a3e29e66f738e1ddfafc99a6714999ef5101fde))


## v0.3.1 (2026-08-20)

### Bug Fixes

- Accept scoped conventional-commit titles in the PR-review check
  ([`6b989bd`](https://github.com/Krande/deputy/commit/6b989bdf5439784bba78b57b16a026eb6459b45d))


## v0.3.0 (2026-08-20)

### Features

- Add `deputy sshkey` — generate an ed25519 key, remembering the email
  ([`29e2516`](https://github.com/Krande/deputy/commit/29e25166db65c0a7cfe684377f05111c3b2831c5))

- Release-watch — scheduled dependency-bump PRs (v0.3.0)
  ([`2c94ad2`](https://github.com/Krande/deputy/commit/2c94ad22f19473ad7ca94a4a011cc9f2cd90a4eb))


## v0.2.0 (2026-08-19)

### Features

- Deputy.toml declarative config + self-contained release defaults (v0.2.0)
  ([`f8923ec`](https://github.com/Krande/deputy/commit/f8923eca099e6825ad444ca5c6d4b592dff0b97e))


## v0.1.0 (2026-08-19)

### Features

- Deputy — CI logic as a testable package
  ([`fd872c2`](https://github.com/Krande/deputy/commit/fd872c228bc78a52ffdf36910a89a61f271a8763))
