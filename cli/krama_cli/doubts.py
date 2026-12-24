"""Look for signs that a fix is wrong although all the tests pass.

Tests only notice what they check. In a trial on six real projects, 3 of 11
fixes that passed every test were wrong. So krama compares each function it
changed with how it was before, and names what looks odd:
    - a value that was used before is not used any more
    - an answer that was worked out before is now always the same
    - both sides of an `if` do the same thing

No model is needed for this. These are only hints: a fix with no hint can be
wrong too, and a fix with a hint can be right.
"""

import ast

MOST_DOUBTS = 5          # more than this and nobody reads them


def functions_of(text):
    """{dotted name: function} for every function in the code."""
    found = {}

    def look(node, above):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = above + child.name
                if not isinstance(child, ast.ClassDef):
                    found[name] = child
                look(child, name + ".")
            else:
                look(child, above)

    look(ast.parse(text), "")
    return found


def names_set(function):
    """The names of the function's inputs and of the variables it sets."""
    args = function.args
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg] if a]
    return dict.fromkeys(names + [node.id for node in ast.walk(function)
                                  if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)])


def names_used(function):
    """The names whose value is really used. `x is None` alone does not use the value of x."""
    only_checked = set()
    for node in ast.walk(function):
        if (isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.Is, ast.IsNot))
                and isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None):
            only_checked.add(node.left)
    return {node.id for node in ast.walk(function)
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store) and node not in only_checked}


def answers(function):
    """The function's return values: (the ones that are always the same, the ones it works out)."""
    values = [node.value for node in ast.walk(function) if isinstance(node, ast.Return) and node.value]
    fixed = [ast.unparse(value) for value in values if isinstance(value, ast.Constant)]
    return fixed, [ast.unparse(value) for value in values if not isinstance(value, ast.Constant)]


def same_sides(function):
    """The conditions of each `if` that does the same thing whether it is true or not."""
    def code(lines):
        return [ast.dump(line) for line in lines]
    return [ast.unparse(node.test) for node in ast.walk(function)
            if isinstance(node, ast.If) and node.orelse and code(node.body) == code(node.orelse)]


def compare(name, before, after):
    """What looks odd in one function, as sentences."""
    found = []
    used, still_used = names_used(before), names_used(after)
    found += [f"`{name}` no longer uses the value of `{value}`." for value in names_set(after)
              if value in used and value not in still_used]
    (fixed, worked_out), (fixed_now, worked_out_now) = answers(before), answers(after)
    if len(fixed_now) > len(fixed) and len(worked_out_now) < len(worked_out):
        gone = next((value for value in worked_out if value not in worked_out_now), worked_out[-1])
        new = next((value for value in fixed_now if fixed_now.count(value) > fixed.count(value)), fixed_now[-1])
        found.append(f"`{name}` now always returns `{new}` in a place where it worked out `{gone}`.")
    old_sides = same_sides(before)
    found += [f"In `{name}`, both sides of `if {test}` do the same thing." for test in same_sides(after)
              if test not in old_sides]
    return found


def find_doubts(changes):
    """`changes` is {path: (the old text, the new text)}. Returns a list of sentences."""
    found = []
    for path, (before, after) in changes.items():
        if not path.endswith(".py"):
            continue
        try:
            old, new = functions_of(before), functions_of(after)
        except (SyntaxError, ValueError):          # it could not even be loaded before: nothing to compare
            continue
        told = set()
        for name, function in sorted(new.items(), key=lambda item: -item[0].count(".")):
            if name in old and ast.dump(old[name]) != ast.dump(function):
                # The deepest first: a function inside another one is part of both, but is told once.
                for doubt in compare(name, old[name], function):
                    if doubt.replace(f"`{name}`", "", 1) not in told:
                        told.add(doubt.replace(f"`{name}`", "", 1))
                        found.append(f"{path}: {doubt}")
    return found[:MOST_DOUBTS]
