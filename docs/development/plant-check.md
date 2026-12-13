# Planted-case checks

A planted-case check proves that a test catches a defect: build and test the clean
tree, plant the defect, rebuild and see the test fail, restore the source, rebuild
and see the test pass again. `scripts/dev/plant_check.py` runs those three steps
and also proves that each build compiled what it claims, by hashing the objects
you name after every build.

## Why the object hashes

A build can keep an old object without saying so. ninja rebuilds an object only
when a source is newer than it. A source restored from a copy (`cp -p` before
the plant, `mv` back after it) keeps its old modification time, which is older
than the planted object, so ninja keeps the planted object. The "restored" run
then tests the planted code, and the failure looks like a broken fix. A judge
run on 2026-12-02 hit this case.

The helper restores with `git apply -R`, which writes the files anew, and then
checks every object against the clean build:

| Step | Build | Objects | Test |
| :--- | :--- | :--- | :--- |
| clean | rebuild | hashed | must pass |
| plant (`git apply <patch>`) | rebuild | each must differ from clean | must fail |
| restore (`git apply -R <patch>`) | rebuild | each must equal clean | must pass |

The restore always runs once the patch is applied, even when a later step fails.

## Run it

Write the defect as a patch against the committed tree, then name the objects it
should change and the test that should catch it:

```bash
# a build without LTO: GCC LTO objects differ on every compile
meson setup build-nolto core -Db_lto=false

# plant: a change to core/src/feature/integer_adm.c, saved as a patch
git diff > /tmp/adm-plant.patch && git checkout -- core/src/feature/integer_adm.c

# build once, so the test program exists when the helper checks its command
ninja -C build-nolto

python3 scripts/dev/plant_check.py --build-dir build-nolto \
  --object src/liblibvmaf_feature.a.p/feature_integer_adm.c.o \
  --plant /tmp/adm-plant.patch \
  -- ./build-nolto/test/test_feature_extractor
```

- `--object` takes a path relative to the build directory; repeat it for more
  objects. `ninja -C build-nolto -t targets all` lists the object paths.
- The default build command is a full `ninja -C <build-dir>` build.
  It relinks every binary, the one under test included.
  `--build-cmd` replaces it: one string, split like a shell would, never run
  by a shell.
- Everything after `--` is the test command. It runs in the work tree
  (`--repo`, default `.`); a program path with a `/` is taken relative to the
  work tree. Run the test from the build directory the helper builds;
  a binary from another build directory is not rebuilt.
- Build and test output goes to the null device: the helper reads return codes
  only. Rerun a command by hand to read its output.
- The patch must edit files in place. A patch that renames or copies a file is
  refused, because `git apply --numstat` names only the destination, and an
  uncommitted change in the source would escape the clean-tree check.
- `--timeout` bounds each build and each test in seconds (default 1800).
- The build must not use GCC LTO. The project default is `b_lto=true`, and GCC
  writes LTO bytecode differently on every compile unless `-frandom-seed` is set,
  so a restored object can never match the clean one. When a named object holds
  `.gnu.lto_` sections, the helper stops after the clean build and says so.

The helper prints one JSON report with the build and test return codes and the
object hashes of each step.

| Exit | Meaning |
| :--- | :--- |
| 0 | proved: all three steps ran and every check held |
| 1 | a check failed; `failures` names each one, the stale-object checks first. A plant that no longer applies after the clean build (the build rewrote a file it touches) fails here too |
| 2 | refused before any build: the patch does not apply, renames or copies a file, or touches a file with uncommitted changes, a command was not found, or an `--object` path is empty |

## Tests

`python3 -m pytest scripts/dev/test_plant_check.py` covers:

- a proved plant, a plant the test misses, a stale restore, and a plant that
  never compiled;
- refusals: a dirty file under the patch (an ASCII and a non-ASCII name), a
  patch that does not apply, a rename patch, an unknown program, and an empty
  object path;
- a failing clean test, a GCC LTO object, a plant that stops applying after
  the clean build, test output over the 4 MiB capture limit, a glob character
  in a patched name, and a check that stops before all three steps;
- program resolution, and the example on this page against its own build
  directory.

The build stub in the tests copies the source to the object path and can stop
copying after a set number of builds, which reproduces the stale object.
