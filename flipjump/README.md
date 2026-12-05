# FlipJump Source Code

In this documentation file you could find information about every python source file in the flipjump module.

> [Visualization of the flipjump codebase](https://mango-dune-07a8b7110.1.azurestaticapps.net/?repo=Tomhea%2Fflipjump)

## The FlipJump Macro-Assembler

The assembler has 4 steps:
- parsing the .fj text files into a dictionary of macros and their ops ([fj_parser.py](assembler/fj_parser.py)).
- resolving (unwinding) the macros (and reps) to get a straight stream of ops ([preprocessor.py](assembler/preprocessor.py)).
- resolving the label values and getting the ops binary data ([assembler.py](assembler/assembler.py)). 
- writing the binary data into the executable ([fjm_writer.py](fjm/fjm_writer.py)).

The whole process is executed within the [assemble()](assembler/assembler.py) function.
![Assembly of calc.fj](../resources/calc__asm.png)

- The [ops.py](assembler/inner_classes/ops.py) file contains the classes of the different assembly ops.
- The [expr.py](assembler/inner_classes/expr.py) file contains the expression class (Expr), which is the code's representation of the assembly mathematical expressions. The expressions are based on numbers and labels.

## The FlipJump Interpreter

The Interpreter ([fjm_run.py](interpreter/fjm_run.py)) dispatches each run to one of three engines:

- **The native engine** ([_fjcore.c](interpreter/_fjcore.c)) - the run-loop in C, used automatically whenever its compiled module is present (prebuilt in the official wheels for Linux/macOS/Windows, every CPython >= 3.11). ~300M fj-ops/s (`python tests/benchmarks/benchmark_interpreter.py`; history in [benchmark_results.md](../tests/benchmarks/benchmark_results.md)). `FLIPJUMP_NO_NATIVE=1` disables it.

  The native engine keeps the words below a flat window of N words in one array (fast), and the words above it in pages (slower; it allocates only the pages the program touches). A run picks N by the first rule that applies:
  1. `fj --flat-max-words N`: N.
  2. `fj --flat-memory`: the whole program (up to its highest segment's end).
  3. the `FLIPJUMP_FLAT_MAX_WORDS` environment variable.
  4. a `.fjm` assembled with `--flat-memory` (unless the run says `--no-flat-memory`): the whole program.
  5. a program of at most 2^24 words: the whole program.
  6. otherwise: 2^23 words.

  The array costs 4 bytes a word (8 at w=64) and the time to fill it at startup; it never changes the speed of an op. If rule 2 or 4 picked N (or `fjm_run.run` got `flat_required=True`) and the array can't be allocated, the run stops and says so; otherwise it runs paged. `FLIPJUMP_NO_FLAT=1` forces paged memory. The mode that ran is `TerminationStatistics.storage_mode`. `fj`, `flipjump.run` / `debug` and `fjm_run.run` follow these rules (`fjm_run.flat_window`), with the same options: `flat_max_words` and `flat_memory`.

  The program loads straight from the `.fjm`'s bytes into the flat array (`Memory.set_words_bytes`, after the storage mode is decided): no Python object per word. `Memory.freeze()` / `reset()` snapshot a loaded flat program and restore it with one memcpy, to re-run it on many inputs.
- **The pure-python fast loop** - the fallback when the native engine isn't built (~4M fj-ops/s). Stores the memory in a dictionary {address: value}, with the memory accesses and IO/termination checks inlined into the loop.
- **The featured loop** - used for tracing, breakpoints, and `--profile` (full per-op statistics). This is the loop the debugger runs on.

All three engines behave identically (same outputs, same termination causes, same op-counts - pinned by the test-suite), support unaligned-word access, and route IO through the same [io_devices](interpreter/io_devices). Devices can also read/write the running program's memory through the [device_memory.py](interpreter/io_devices/device_memory.py) hook (the screen does not: its commands carry their data in the output stream - see [io_devices/README.md](interpreter/io_devices/README.md)).

The whole interpretation is done within the [run()](interpreter/fjm_run.py) function (also uses the [fjm_reader.py](fjm/fjm_reader.py) to read the fjm file - i.e. to get the flipjump program memory from the compiled fjm file).  
More about [how to run](../README.md#how-to-run).
![Running the compiled calculator](../resources/calc__run.png)

### The Debugger

The Interpreter has a built-in CLI debugger, activated by specifying breakpoints (via the [breakpoints.py](interpreter/debugging/breakpoints.py) `BreakpointHandler`) - take a look at the [debugging documentation](interpreter/debugging/README.md).

### Macro Usage

The [macro_usage_graph.py](interpreter/debugging/macro_usage_graph.py) file exports a feature to present the macro-usage (which are the most used macros, and what % do they take from the overall flipjump ops) in a graph.  
In order to view it, run the assembler with `--stats` (requires plotly to be installed (installed automatically with `pip install flipjump[stats]`)).  
For example:
![The macro-usage statistics of calc.fj](../resources/calc_stats.png)

## The Using-FlipJump Files

- The [flipjump_cli.py](flipjump_cli.py) file is the main FlipJump cli-script. run with --help to see its capabilities. The `fj` utility runs the main() of this file.
- The [flipjump_quickstart.py](flipjump_quickstart.py) file contains the fundamental assemble/run functions that are exposed to the users. They are wrappers to the inner api. These are the functions that will be exported when you `import flipjump`.
- The [native.py](native.py) file gives python code the native engine's memory (`flipjump.native.Memory`), to load words, attach an io device and run them itself; a run returns a `RunResult` with named fields. Its docstring has an example.

### FJM versions

The .fjm file currently has 5 versions:

- Version 0: The basic version
- Version 1: The normal version (more configurable than the basic version)
- Version 2: The relative-jumps version (good for further compression)
- Version 3: The compressed version
- Version 4: The compressed-segments version (version 3, with the segment table compressed too)

You can specify the version you want with the `-v VERSION` flag.  
The assembler chooses **by default** version **4** if the `--outfile` is specified, and version **1** if it isn't. 

### Run defaults in the .fjm

A .fjm can hold the io device and the flat memory it runs with by default, so `fj --run game.fjm` is all it takes:

```bash
fj --asm game.fj -o game.fjm --io-mode pc --flat-memory
fj --run game.fjm         # runs in the pc window, in flat memory
```

`--io MODE`, `--flat-memory` and `--no-flat-memory` override them at run time. From python, `flipjump.assemble(io_mode=, flat_memory=)` writes them, and `flipjump.run` / `debug` follow them (an `io_device`, or `flat_memory=True / False`, overrides them).

### Generated Label Names

The generated label string is a concatenation of the macro call tree, each separated by '---', and finish with the label local-name.

Each macro call string is as follows:\
short_file_name **:** line **:** macro_called

So if a->bit.b->hex.c->my_label: (a, bit.b called from file f2 lines 3,5; hex.c from file s1, line 72), the label's name will be:\
f2:3:a---f2:5:bit.b---s1:72:hex.c---my_label

On a rep-call (on index==i), the macro call string is:\
short_file_name : line : rep{i} : macro_called\
for example: f1:32:rep6:hex.print---f2:17:print_bit---print_label

the short_file_name is (by default) s1,s2,s3,... for the standard library files (in the order of [stl/conf.json - all](stl/conf.json)),
and f1,f2,f3,... for the compiled .fj files, in the order they are mentioned to the compiler (or appear in the test-line).

You can place breakpoints to stop on specific labels using the `-d`, followed by a  `-b` and a label name. You cal also use `-B` instead of `-d` in order to stop on all labels that contain a substring. 

See the example at the [Debugging Readme](interpreter/debugging/README.md)

## The Table Pool

`fj --pool-tables` makes the program run fewer ops, with the same behavior. It moves the stl's lookup tables (the `__relocatable__` macros, like the tables of `hex.exact_xor` and of the bit shifts) to blocks right above the program, where they are cheap to arm. The code is in [table_pool.py](assembler/inner_classes/table_pool.py).

A table of one op stays in place: a table has at least two. A table also stays in place when moving it would change an operand that names a label (an offset from another label into or across the table). The assembler refuses the program, and says why, when that operand comes too late to keep the table in place, when the tables don't fit in the memory, or when a `rep` count, a `pad`, a `reserve` size or a `segment` address is computed from the address of code after a moved table.

The pool does not check these, so a program that depends on one of them may run differently with it:
- an address used as a number beyond a sum of labels and constants (printing `(L >> 6) & 15`, say; storing a pointer or retargeting a jump that way is fine).
- a number used as an address (`;0x280` names no label, and `wflip x+w, 0x200` arms no table the pool knows).
- what the padding ops of a `pad` hold.
- a flip of a dispatch word at or above the `pad` alignment of the table armed in it.
- a dispatch word that is armed without a jump, and jumped through by the wflip that disarms it.
- an index past a table's last op: without the pool it lands on the code after the table, with it in an empty place.

`__relocatable__` is a reserved namespace: a macro whose innermost namespace has that name is a table the pool may move.

The pool also pins dispatch words: a pinned word rests at its block's base, so arming it flips only the table's index bits.

Without `--pin-all-but` the pool pins only the words it can tell are safe to pin:
- in a program that uses pointers, no word at all (its tables still move);
- in a program that does not, every word but those an `a;b` op jumps through.

A program uses pointers if it calls an stl macro that reads, writes, flips or jumps through a pointer: a macro that names `bit.pointers.to_flip` / `to_jump` or `hex.pointers.to_flip` / `to_jump` (`hex.read_hex`, `hex.ptr_jump`, and so on). `ptr_init` and the pointer arithmetic (`hex.ptr_inc`, `hex.ptr_add`) do not count. The pool does not see pointer code that is not the stl's: a program with its own must use `--pin-all-but`, or `--pool-options pin-words=0`.

`--pin-all-but d0,d1:1` pins every word but those of the cells named: `d0` up to the next label, and `d1` for one op. Name every cell the program reads or writes through a pointer, and every cell whose dispatch word is jumped through while no table is armed in it. A missing cell makes the program run wrong. `--pin-all-but ""` names no cell: it pins every word, the ones an `a;b` op jumps through too.

`--pool-options pin-words=0` pins no word in any program: the tables still move, as in a program that uses pointers. It is the way out for a program with pointer code of its own, when naming its cells is not worth it.

The `table pool:` line `fj` prints says how many tables moved and how many words were pinned; the lines under it say what stayed in place, and why. `--pool-options` tunes the pool's layout (see `fj -h`).

## More Files

- The [fjm_consts.py](fjm/fjm_consts.py) contains the constants needed for interacting with the fjm format (used by the [fjm_reader.py](fjm/fjm_reader.py) + [fjm_writer.py](fjm/fjm_writer.py)).
- The [utils/](utils) folder contains common utilities used and shared by the entire project:
  - [utils/classes.py](utils/classes.py) - contains the common classes used in the entire project
  - [utils/functions.py](utils/functions.py) - contains the common utility functions used in the entire project
  - [utils/constants.py](utils/constants.py) - contains the project's constants and definitions.
  - [utils/exceptions.py](utils/exceptions.py) - contains all the project's exceptions.
- The [interpreter/io_devices/](interpreter/io_devices) folder contains modules for different Input/Output-handling classes (can be passed as a parameter to the interpreter). 
  - The standard one is [StandardIO.py](interpreter/io_devices/StandardIO.py), which takes its input from the standard input, and write its output to the standard output.
  - The tests use the [FixedIO.py](interpreter/io_devices/FixedIO.py), which takes a defined input and remembers its output.
  - If you want to assert that your program takes no input and generates no output, use the [BrokenIO.py](interpreter/io_devices/BrokenIO.py), which raises exception on every input/output.
  - Finally, the pure abstract IO handler class - [IODevice.py](interpreter/io_devices/IODevice.py).

# Read More

The FlipJump source is built in a way that allows simple addition of new features.

Every addition should be supported from the parsing level, up to the phase that is disappears (and probably is replaced with some flipjump ops). See the `assemble()` function in [assembler](assembler/assembler.py) to better understand the assembler 'pipeline'.

For example, if you want to add a new operation `a@b` that calculates _a^2+b^2_ or `a!` for _factorial(a)_, it is simple as adding a parsing rule in [fj_parser.py](assembler/fj_parser.py), and then adding the function to the op_string_to_function() in [expr.py](assembler/inner_classes/expr.py). That's it.

