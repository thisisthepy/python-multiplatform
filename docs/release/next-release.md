# Notes of the next release (draft of 2027-01-03; the owner sets version and date)

What `develop` has and [3.15.0-1](https://github.com/thisisthepy/python-multiplatform/releases/tag/v3.15.0-1) does not. Entries marked (*) are
in the test run of 2027-01-03 and not merged yet.

## Before you update

**A program of `typedpython aot-build` that compiled before can now be refused.** Such a program no longer contains a garbage
collector for cycles. When objects of two classes can refer to each other in a circle, the build stops (#735):

```
pets.py:22: error aot/cycle-possible: `Pet` can form a reference cycle through `Owner.pet` and `Pet.owner`: ...
```

There are two ways to go on:

1. **Make one of the two references weak.** This is plain Python and means the same in CPython. In `Pet`, write
   `owner: "weakref.ref[Owner]"` and `self.owner = weakref.ref(owner)`, and read it with `owner = rex.owner()`, which is `None` once the owner is gone.
2. **Allow the collector for that module**, and the program runs as before:

   ```
   typedpython aot-build pets.py -o pets --allow-collector pets
   ```

   The option can be given more than once, and `aot-check` and `aot-lib` take it too. The build says which modules brought the collector in.

The build looks at the whole program first, so most classes that only look circular, such as trees, need neither. Functions marked `@compiled`, which run
inside CPython, are not affected.

## For apps in Kotlin

- **A Python function can be given where Kotlin wants a function**: `button.onClick = f` and `button.listen(f)` on your own bound classes. In
  3.15.0-1 this raised a `ClassCastException`, and a callback in a library's class could run only once (#744).
- **The Android packages say which Python they carry**, as the others did. In 3.15.0-1 this was missing from the metadata; the
  packages themselves were right (#764).
- The README lists what a new project needs to use the release from Maven Central. Android needs `compileSdk` 37.1 (#742).

## TypedPython

- **Call a C library from Python code, with and without Python (#443).** Declare its functions with `typedpython.extern`. In CPython they are
  called in the shared library, and `aot-build --link-lib` links the static one into the executable. Text, bytes, lists, errors and objects of the library
  work, and files can lie beside the program or (*) inside it. The names are a proposal and may still change.
- **`@spec`: a requirement that is its own test (#736).** Write a sentence and a check, and `typedpython spec` tries it with 200 made values and
  shows the smallest one that fails. `--compiled` runs the same on compiled code. It has no dependency, and pytest finds the specs too. (*) A spec
  that passed is not run again until something it depends on changes, and `specs.toml` lists the requirements. "Tested only" in its output means what it says: tried, not proved.
- **Weak references** (`weakref.ref`) in compiled programs (#748).
- (*) `sys.argv[1:]` and `print(..., flush=True)` in compiled programs, and a loop in the main block of a program of several files (#777, #772).
- Repaired: cycles that were made only inside a loop over a dict were never freed (#749); `float(n)` and `math.log` of very large whole numbers behave as in CPython.

(*) The guide has a page with examples of all this, in English and Korean (#774).

## Known limits

- A reference cycle through a field declared as `PyObject` in a Kotlin object is still not freed. Set the field to null, close the
  `PyObject`, or let the callback hold the proxy by `weakref` (#737).
- A library made with `aot-lib` cannot call a C library yet.
- On Windows `aot-build` can leave a `.lib` and an `.exp` file beside a program that links a C library; they are not needed. (A repair is in the next test run, #778.)

## Not tried yet

- This state as an app on a real phone.
- The guide's examples on Linux and Windows; they were run on macOS. The automatic tests do run on all three.
- The metadata of the Android packages in a published release. The build's own listing is right.
