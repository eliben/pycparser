# ------------------------------------------------------------------------------
# pycparser: ast_transforms.py
#
# Some utilities used by the parser to create a friendlier AST.
#
# Eli Bendersky [https://eli.thegreenplace.net/]
# License: BSD
# ------------------------------------------------------------------------------

from copy import deepcopy
from typing import Any, cast

from . import c_ast


def fix_switch_cases(switch_node: c_ast.Switch) -> c_ast.Switch:
    """The 'case' statements in a 'switch' come out of parsing with one
    child node, so subsequent statements are just tucked to the parent
    Compound. Additionally, consecutive (fall-through) case statements
    come out messy. This is a peculiarity of the C grammar. The following:

        switch (myvar) {
            case 10:
                k = 10;
                p = k + 1;
                return 10;
            case 20:
            case 30:
                return 20;
            default:
                break;
        }

    Creates this tree (pseudo-dump):

        Switch
            ID: myvar
            Compound:
                Case 10:
                    k = 10
                p = k + 1
                return 10
                Case 20:
                    Case 30:
                        return 20
                Default:
                    break

    The goal of this transform is to fix this mess, turning it into the
    following:

        Switch
            ID: myvar
            Compound:
                Case 10:
                    k = 10
                    p = k + 1
                    return 10
                Case 20:
                Case 30:
                    return 20
                Default:
                    break

    A fixed AST node is returned. The argument may be modified.
    """
    assert isinstance(switch_node, c_ast.Switch)
    if isinstance(switch_node.stmt, c_ast.AttributedStatement):
        attributed = switch_node.stmt
        switch_node.stmt = attributed.stmt
        fix_switch_cases(switch_node)
        attributed.stmt = switch_node.stmt
        switch_node.stmt = attributed
        return switch_node
    # Pragmas written before the body leave it inside the Compound that holds
    # them, so the block with the cases is one level down.
    index = _pragma_wrapped(
        switch_node.stmt, (c_ast.Compound, c_ast.AttributedStatement)
    )
    if index is not None:
        wrapper: Any = switch_node.stmt
        switch_node.stmt = wrapper.block_items[index]
        fix_switch_cases(switch_node)
        wrapper.block_items[index] = switch_node.stmt
        switch_node.stmt = wrapper
        return switch_node
    if not isinstance(switch_node.stmt, c_ast.Compound):
        return switch_node

    # The new Compound child for the Switch, which will collect children in the
    # correct order
    new_compound = c_ast.Compound([], switch_node.stmt.coord)

    # The last Case/Default node
    last_case: c_ast.Case | c_ast.Default | None = None

    # Goes over the children of the Compound below the Switch, adding them
    # either directly below new_compound or below the last Case as appropriate
    # (for `switch(cond) {}`, block_items would have been None)
    for child in switch_node.stmt.block_items or []:
        if isinstance(child, (c_ast.Case, c_ast.Default)):
            # If it's a Case/Default:
            # 1. Add it to the Compound and mark as "last case"
            # 2. If its immediate child is also a Case or Default, promote it
            #    to a sibling.
            new_compound.block_items.append(child)
            _extract_nested_case(child, new_compound.block_items)
            last_case = new_compound.block_items[-1]
        else:
            # Other statements are added as children to the last case, if it
            # exists.
            if last_case is None:
                new_compound.block_items.append(child)
            else:
                last_case.stmts.append(child)

    switch_node.stmt = new_compound
    return switch_node


def _pragma_wrapped(node: c_ast.Node, types: tuple[type, ...]) -> int | None:
    """Index of the statement in the Compound the parser adds for pragmas.

    A pragma written before a statement is kept in a Compound together with
    that statement. Returns the statement's index when it has one of *types*,
    and None for any other node, including a block written in the source.
    """
    if not isinstance(node, c_ast.Compound):
        return None
    items = node.block_items or []
    if len(items) < 2 or not all(isinstance(item, c_ast.Pragma) for item in items[:-1]):
        return None
    return len(items) - 1 if isinstance(items[-1], types) else None


def _extract_nested_case(
    case_node: c_ast.Case | c_ast.Default, stmts_list: list[c_ast.Node]
) -> None:
    """Recursively extract consecutive Case statements that are made nested
    by the parser and add them to the stmts_list.
    """
    nested: Any = case_node.stmts[0]
    # A pragma between two case statements wraps the second one; keep the
    # directives under this case and promote the case they precede.
    index = _pragma_wrapped(nested, (c_ast.Case, c_ast.Default))
    if index is not None:
        case_node.stmts[:] = nested.block_items[:index]
        nested = nested.block_items[index]
    elif isinstance(nested, (c_ast.Case, c_ast.Default)):
        case_node.stmts.pop()
    else:
        return
    stmts_list.append(nested)
    _extract_nested_case(nested, stmts_list)


def fix_atomic_specifiers(
    decl: c_ast.Decl | c_ast.Typedef | c_ast.Typename,
) -> c_ast.Decl | c_ast.Typedef | c_ast.Typename:
    """Atomic specifiers like _Atomic(type) are unusually structured,
    conferring a qualifier upon the contained type.

    This function fixes a decl with atomic specifiers to have a sane AST
    structure, by removing spurious Typename->TypeDecl pairs and attaching
    the _Atomic qualifier in the right place.
    """
    # There can be multiple levels of _Atomic in a decl; fix them until a
    # fixed point is reached.
    while True:
        decl, found = _fix_atomic_specifiers_once(decl)
        if not found:
            break

    # Match the declaration's qualifiers to the innermost TypeDecl, as for
    # ordinary declarations. Qualifiers moved onto pointers belong only on
    # those PtrDecl nodes. Also restore the name lost with the wrapper TypeDecl.
    typ: Any = decl
    while not isinstance(typ, c_ast.TypeDecl):
        try:
            typ = typ.type
        except AttributeError:
            return decl
    decl.quals = typ.quals[:]
    if typ.declname is None:
        typ.declname = decl.name

    return decl


def _fix_atomic_specifiers_once(
    decl: c_ast.Decl | c_ast.Typedef | c_ast.Typename,
) -> tuple[c_ast.Decl | c_ast.Typedef | c_ast.Typename, bool]:
    """Performs one 'fix' round of atomic specifiers.
    Returns (modified_decl, found) where found is True iff a fix was made.
    """
    parent: Any = decl
    grandparent: Any = None
    node: Any = decl.type
    while node is not None:
        if isinstance(node, c_ast.Typename) and "_Atomic" in node.quals:
            break
        try:
            grandparent = parent
            parent = node
            node = node.type
        except AttributeError:
            # If we've reached a node without a `type` field, it means we won't
            # find what we're looking for at this point; give up the search
            # and return the original decl unmodified.
            return decl, False

    assert isinstance(parent, c_ast.TypeDecl)
    assert grandparent is not None
    # _Atomic(T) cannot wrap an array or function type (C11 6.7.2.4p3). Such a T
    # has no `quals` to merge below, so report it instead of letting the attach
    # raise AttributeError out of parse().
    if isinstance(node.type, (c_ast.ArrayDecl, c_ast.FuncDecl)):
        # Imported here to avoid a circular import at module load time.
        from .c_parser import ParseError

        raise ParseError(
            f"{node.coord}: _Atomic cannot be applied to array or function type"
        )
    # Declaration specifiers are shared by comma-separated declarators. Copy
    # the contained type before attaching qualifiers, coordinates, and a name.
    typ = deepcopy(node.type)
    if typ.coord is None:
        # Preserve the declarator coord for _Atomic(T) so TypeDecl doesn't lose
        # its location when we replace the wrapper Typename.
        typ.coord = parent.coord
    # Qualifiers outside _Atomic(T) apply to T itself. In particular, const in
    # const _Atomic(int *) qualifies the pointer, not the pointed-to int.
    typ.quals = parent.quals + typ.quals
    if "_Atomic" not in typ.quals:
        typ.quals.append("_Atomic")
    # Attributes after the declarator's identifier live on the wrapper
    # TypeDecl; move them to the TypeDecl that will carry the name, so
    # _Atomic(int) x [[deprecated]] keeps its attribute.
    if parent.attributes:
        inner: Any = typ
        while not isinstance(inner, c_ast.TypeDecl):
            inner = inner.type
        inner.attributes = inner.attributes + parent.attributes
    cast(Any, grandparent).type = typ
    return decl, True
