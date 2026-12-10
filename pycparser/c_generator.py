# ------------------------------------------------------------------------------
# pycparser: c_generator.py
#
# C code generator from pycparser AST nodes.
#
# Eli Bendersky [https://eli.thegreenplace.net/]
# License: BSD
# ------------------------------------------------------------------------------
import re
from collections.abc import Callable
from typing import ClassVar

from . import c_ast


class CGenerator:
    """Uses the same visitor pattern as c_ast.NodeVisitor, but modified to
    return a value from each visit method, using string accumulation in
    generic_visit.
    """

    indent_level: int
    reduce_parentheses: bool

    def __init__(self, reduce_parentheses: bool = False) -> None:
        """Constructs C-code generator

        reduce_parentheses:
            if True, eliminates needless parentheses on binary operators
        """
        # Statements start with indentation of self.indent_level spaces, using
        # the _make_indent method.
        self.indent_level = 0
        self.reduce_parentheses = reduce_parentheses

    def _make_indent(self) -> str:
        return " " * self.indent_level

    def visit(self, node: c_ast.Node) -> str:
        method = "visit_" + node.__class__.__name__
        return getattr(self, method, self.generic_visit)(node)

    def generic_visit(self, node: c_ast.Node | None) -> str:
        if node is None:
            return ""
        else:
            return "".join(self.visit(c) for c_name, c in node.children())

    def visit_Constant(self, n: c_ast.Constant) -> str:
        return n.value

    def visit_ID(self, n: c_ast.ID) -> str:
        return n.name

    def _generate_attributes(self, attributes: list[c_ast.AttributeSpecifier]) -> str:
        return " ".join(self.visit(attribute) for attribute in attributes)

    def visit_Attribute(self, n: c_ast.Attribute) -> str:
        s = (n.namespace + "::" if n.namespace is not None else "") + n.name
        if n.arguments is not None:
            s += "(" + n.arguments + ")"
        return s

    def visit_AttributeSpecifier(self, n: c_ast.AttributeSpecifier) -> str:
        return "[[" + ", ".join(self.visit(a) for a in n.attributes) + "]]"

    def visit_AttributeDeclaration(self, n: c_ast.AttributeDeclaration) -> str:
        return self._generate_attributes(n.attributes)

    def visit_AttributedType(self, n: c_ast.AttributedType) -> str:
        return self.visit(n.type) + " " + self._generate_attributes(n.attributes)

    def visit_AttributedStatement(self, n: c_ast.AttributedStatement) -> str:
        return (
            self._generate_attributes(n.attributes)
            + " "
            + self._generate_stmt(n.stmt).lstrip()
        )

    def visit_Pragma(self, n: c_ast.Pragma) -> str:
        if isinstance(n.string, c_ast.Constant):
            return "_Pragma(" + self.visit(n.string) + ")"
        ret = "#pragma"
        if n.string:
            ret += " " + n.string
        return ret

    def visit_ArrayRef(self, n: c_ast.ArrayRef) -> str:
        arrref = self._parenthesize_unless_simple(n.name)
        return arrref + "[" + self._visit_expr(n.subscript, allow_comma=True) + "]"

    def visit_StructRef(self, n: c_ast.StructRef) -> str:
        sref = self._parenthesize_unless_simple(n.name)
        return sref + n.type + self.visit(n.field)

    def visit_FuncCall(self, n: c_ast.FuncCall) -> str:
        fref = self._parenthesize_unless_simple(n.name)
        # ExprList here separates arguments; visit_ExprList handles each argument.
        args = self.visit(n.args) if n.args is not None else ""
        return fref + "(" + args + ")"

    def visit_GenericSelection(self, n: c_ast.GenericSelection) -> str:
        # The controlling and association expressions are assignment-expressions:
        # preserve parentheses around comma expressions with _visit_expr.
        expr = self._visit_expr(n.expr)
        associations = ", ".join(self.visit(a) for a in n.associations)
        return f"_Generic({expr}, {associations})"

    def visit_GenericAssociation(self, n: c_ast.GenericAssociation) -> str:
        typ = self.visit(n.type) if n.type is not None else "default"
        return f"{typ}: {self._visit_expr(n.expr)}"

    def visit_UnaryOp(self, n: c_ast.UnaryOp) -> str:
        match n.op:
            case "sizeof":
                # Always parenthesize the argument of sizeof since it can be
                # a name.
                return f"sizeof({self._visit_expr(n.expr, allow_comma=True)})"
            case "p++":
                operand = self._parenthesize_unless_simple(n.expr)
                return f"{operand}++"
            case "p--":
                operand = self._parenthesize_unless_simple(n.expr)
                return f"{operand}--"
            case _:
                operand = self._parenthesize_unless_simple(n.expr)
                return f"{n.op}{operand}"

    # Precedence map of binary operators:
    precedence_map: ClassVar[dict[str, int]] = {
        # Should be in sync with c_parser.CParser.precedence
        # Higher numbers are stronger binding
        "||": 0,  # weakest binding
        "&&": 1,
        "|": 2,
        "^": 3,
        "&": 4,
        "==": 5,
        "!=": 5,
        ">": 6,
        ">=": 6,
        "<": 6,
        "<=": 6,
        ">>": 7,
        "<<": 7,
        "+": 8,
        "-": 8,
        "*": 9,
        "/": 9,
        "%": 9,  # strongest binding
    }

    def visit_BinaryOp(self, n: c_ast.BinaryOp) -> str:
        # Note: all binary operators are left-to-right associative
        # Unary expressions bind more tightly than every binary operator.
        #
        # If `n.left.op` has a stronger or equally binding precedence in
        # comparison to `n.op`, no parenthesis are needed for the left:
        # e.g., `(a*b) + c` is equivalent to `a*b + c`, as well as
        #       `(a+b) - c` is equivalent to `a+b - c` (same precedence).
        # If the left operator is weaker binding than the current, then
        # parentheses are necessary:
        # e.g., `(a+b) * c` is NOT equivalent to `a+b * c`.
        lval_str = self._parenthesize_if(
            n.left,
            lambda d: (
                not (
                    self._is_simple_node(d)
                    or self.reduce_parentheses
                    and (
                        isinstance(d, c_ast.UnaryOp)
                        or isinstance(d, c_ast.BinaryOp)
                        and self.precedence_map[d.op] >= self.precedence_map[n.op]
                    )
                )
            ),
        )
        # If `n.right.op` has a stronger -but not equal- binding precedence,
        # parenthesis can be omitted on the right:
        # e.g., `a + (b*c)` is equivalent to `a + b*c`.
        # If the right operator is weaker or equally binding, then parentheses
        # are necessary:
        # e.g., `a * (b+c)` is NOT equivalent to `a * b+c` and
        #       `a - (b+c)` is NOT equivalent to `a - b+c` (same precedence).
        rval_str = self._parenthesize_if(
            n.right,
            lambda d: (
                not (
                    self._is_simple_node(d)
                    or self.reduce_parentheses
                    and (
                        isinstance(d, c_ast.UnaryOp)
                        or isinstance(d, c_ast.BinaryOp)
                        and self.precedence_map[d.op] > self.precedence_map[n.op]
                    )
                )
            ),
        )
        return f"{lval_str} {n.op} {rval_str}"

    def visit_Assignment(self, n: c_ast.Assignment) -> str:
        rval_str = self._parenthesize_if(
            n.rvalue, lambda n: isinstance(n, c_ast.Assignment)
        )
        return f"{self._visit_expr(n.lvalue)} {n.op} {rval_str}"

    def visit_IdentifierType(self, n: c_ast.IdentifierType) -> str:
        return " ".join(n.names)

    def visit_InferredType(self, n: c_ast.InferredType) -> str:
        # The auto storage specifier is emitted by the enclosing declaration.
        return ""

    def visit_TypeOf(self, n: c_ast.TypeOf) -> str:
        return f"{n.op}({self._visit_expr(n.expr)})"

    def visit_BitIntType(self, n: c_ast.BitIntType) -> str:
        sign = n.signedness + " " if n.signedness else ""
        return f"{sign}_BitInt({self._visit_expr(n.width)})"

    def _visit_expr(self, n: c_ast.Node, *, allow_comma: bool = False) -> str:
        """Render an expression or initializer with its required delimiters.

        Full expression contexts (returns, conditions, subscripts, etc.) allow
        bare commas. Individual arguments and initializers need comma grouping.
        Statement expressions always need their own parentheses.
        """
        match n:
            case c_ast.InitList():
                return "{" + self.visit(n) + "}"
            case c_ast.ExprList() if allow_comma:
                return self.visit(n)
            case c_ast.ExprList() | c_ast.Compound():
                return "(" + self.visit(n) + ")"
            case _:
                return self.visit(n)

    def visit_Decl(self, n: c_ast.Decl, no_type: bool = False) -> str:
        # Later declarations in a DeclList omit the shared specifiers, but
        # still need their own pointer, array, and function declarator parts.
        s = (
            self._generate_type(n.type, emit_base_type=False)
            if no_type
            else self._generate_decl(n)
        )
        if n.bitsize:
            s += " : " + self._visit_expr(n.bitsize)
        if n.init:
            s += " = " + self._visit_expr(n.init)
        return s

    def visit_DeclList(self, n: c_ast.DeclList) -> str:
        s = self.visit(n.decls[0])
        for decl in n.decls[1:]:
            if isinstance(decl, c_ast.Pragma):
                # A for initializer can have pragmas before its semicolon.
                # Keep directives on their own lines, without a comma.
                s += "\n" + self._make_indent() + self.visit(decl)
            else:
                s += ", " + self.visit_Decl(decl, no_type=True)
        if isinstance(n.decls[-1], c_ast.Pragma):
            s += "\n" + self._make_indent()
        return s

    def _defined_type(
        self, n: c_ast.Node
    ) -> c_ast.Struct | c_ast.Union | c_ast.Enum | None:
        """Return the struct, union, or enum body this declarator defines.

        ``union { struct a b; } u, *uu`` both return that same union node.
        ``struct Foo x`` has no body, so it returns None. Callers compare
        the result with ``is``: two anonymous structs that only look alike
        are different nodes. Attribute wrappers are skipped too, since
        each declarator can have its own wrapper around the shared body.
        """
        if not isinstance(n, (c_ast.Decl, c_ast.Typedef)):
            return None
        typ = n.type
        while isinstance(
            typ,
            (
                c_ast.PtrDecl,
                c_ast.ArrayDecl,
                c_ast.FuncDecl,
                c_ast.TypeDecl,
                c_ast.AttributedType,
            ),
        ):
            typ = typ.type
        if isinstance(typ, (c_ast.Struct, c_ast.Union)) and typ.decls is not None:
            return typ
        if isinstance(typ, c_ast.Enum) and typ.values is not None:
            return typ
        return None

    def _same_decl_specs(self, left: c_ast.Node, right: c_ast.Node) -> bool:
        """Return whether two declarators have the same specifiers.

        ``static struct { int a; } x, y`` matches: both names are
        ``static``. ``static struct { int a; } x`` followed by
        ``struct { int a; } y`` does not, because only ``x`` is ``static``.
        Qualifiers, alignment, and function specifiers are compared too.
        """
        if type(left) is not type(right):
            return False
        if isinstance(left, c_ast.Decl) and isinstance(right, c_ast.Decl):
            return (
                left.quals == right.quals
                and left.align == right.align
                and left.storage == right.storage
                and left.funcspec == right.funcspec
            )
        if isinstance(left, c_ast.Typedef) and isinstance(right, c_ast.Typedef):
            return left.quals == right.quals and left.storage == right.storage
        return False

    def _coalesce_defined_types(
        self, nodes: list[c_ast.Node], block_scope: bool = False
    ) -> list[c_ast.Node | list[c_ast.Node]]:
        """Group consecutive declarators that share one type definition.

        ``union { struct a b; } u, *uu = &u`` is one group: both names
        point at that union and their specifiers match.
        ``struct { int a; } x; struct { int a; } y;`` stays two items,
        because those are different definition nodes. One name on its
        own, or a name whose specifiers differ from the next, is left
        alone.
        """
        grouped: list[c_ast.Node | list[c_ast.Node]] = []
        index = 0
        while index < len(nodes):
            node = nodes[index]
            defined = self._defined_type(node)
            if defined is None:
                end, hides = (
                    self._same_specifier_run(nodes, index)
                    if block_scope
                    else (index + 1, False)
                )
                if hides:
                    grouped.append(list(nodes[index:end]))
                else:
                    grouped.extend(nodes[index:end])
                index = end
                continue
            end = index + 1
            while end < len(nodes) and self._same_decl_specs(node, nodes[end]):
                if self._defined_type(nodes[end]) is not defined:
                    break
                end += 1
            if end == index + 1:
                grouped.append(node)
            else:
                grouped.append(list(nodes[index:end]))
            index = end
        return grouped

    def _same_specifier_run(
        self, nodes: list[c_ast.Node], index: int
    ) -> tuple[int, bool]:
        """Find later declarators that repeat the specifiers of ``nodes[index]``.

        Returns the end of that run and whether it must stay one declaration:
        in block scope, ``T T, U;`` gives U the type T, but ``T T; T U;`` is
        invalid because T names the variable by the time the second
        declaration starts. The same holds for ``typeof(T) T, U;`` and
        ``alignas(T) int T, U;``.
        """
        node = nodes[index]
        spec = self._specifier_key(node)
        if spec is None:
            return index + 1, False
        key, names = spec
        end = index + 1
        while end < len(nodes) and self._same_decl_specs(node, nodes[end]):
            other = self._specifier_key(nodes[end])
            if other is None or other[0] != key:
                break
            end += 1
        if end == index + 1:
            return end, False
        for decl in nodes[index : end - 1]:
            if isinstance(decl, c_ast.Decl) and decl.name in names:
                return end, True
        return end, False

    def _specifier_key(
        self, n: c_ast.Node
    ) -> tuple[tuple[str, int | None, int | None, int | None], set[str]] | None:
        """Return what identifies the specifiers of a block-scope Decl, and the
        names whose redeclaration requires keeping its declarators together.

        A plain typedef name compares by text: when a declarator hides it, a
        later separate declaration using it would be invalid, so merging such
        declarations is safe. Specifiers that contain expressions,
        like typeof(x) or alignas(x), stay valid after x is redeclared, so
        they only compare equal within one declaration, whose declarators
        share these nodes. Struct, union and enum specifiers return None:
        definitions are grouped by _defined_type.
        """
        if not isinstance(n, c_ast.Decl):
            return None
        typ = n.type
        while isinstance(typ, (c_ast.PtrDecl, c_ast.ArrayDecl, c_ast.FuncDecl)):
            typ = typ.type
        if not isinstance(typ, c_ast.TypeDecl):
            return None
        base = typ.type
        while isinstance(base, c_ast.AttributedType):
            base = base.type
        if isinstance(base, (c_ast.Struct, c_ast.Union, c_ast.Enum)):
            return None
        type_text = self.visit(typ.type)
        if isinstance(base, c_ast.IdentifierType):
            type_id = None
            names = set(base.names)
        else:
            type_id = id(base)
            names = set(re.findall(r"[A-Za-z_$][\w$]*", self.visit(base)))
        align_id = None
        align = ""
        if n.align:
            align_id = id(n.align)
            align = " ".join(self.visit(a) for a in n.align)
            names.update(re.findall(r"[A-Za-z_$][\w$]*", align))
        # Attribute arguments can mention names too; like alignas, they only
        # match within one declaration, whose declarators share the list.
        attributes_id = id(n.attributes) if n.attributes else None
        attributes = self._generate_attributes(n.attributes) if n.attributes else ""
        key = (f"{attributes}\0{align}\0{type_text}", type_id, align_id, attributes_id)
        return key, names

    def _visit_decl_group(self, nodes: list[c_ast.Node]) -> str:
        """Emit a group as one declaration, with the body on the first name.

        ``typedef struct { int a; } B, C`` keeps a single ``typedef`` and
        one body. ``struct { int a; } x, *y`` keeps ``*y`` on that same
        declaration instead of repeating the struct.
        """
        first = nodes[0]
        if isinstance(first, c_ast.Typedef):
            extras: list[str] = []
            for decl in nodes[1:]:
                if not isinstance(decl, c_ast.Typedef):
                    raise TypeError("typedef group contains a non-typedef")
                extras.append(self._generate_type(decl.type, emit_base_type=False))
            return self.visit(first) + ", " + ", ".join(extras)
        decls: list[c_ast.Decl] = []
        for decl in nodes:
            if not isinstance(decl, c_ast.Decl):
                raise TypeError("declaration group contains a non-declaration")
            decls.append(decl)
        return self.visit(c_ast.DeclList(decls))

    def visit_Typedef(self, n: c_ast.Typedef) -> str:
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        if n.storage:
            s += " ".join(n.storage) + " "
        s += self._generate_type(n.type)
        return s

    def visit_Cast(self, n: c_ast.Cast) -> str:
        s = "(" + self._generate_type(n.to_type, emit_declname=False) + ")"
        return s + " " + self._parenthesize_unless_simple(n.expr)

    def visit_ExprList(self, n: c_ast.ExprList) -> str:
        visited_subexprs = []
        for expr in n.exprs:
            visited_subexprs.append(self._visit_expr(expr))
        return ", ".join(visited_subexprs)

    def visit_InitList(self, n: c_ast.InitList) -> str:
        visited_subexprs = []
        for expr in n.exprs:
            visited_subexprs.append(self._visit_expr(expr))
        return ", ".join(visited_subexprs)

    def visit_Enum(self, n: c_ast.Enum) -> str:
        return self._generate_struct_union_enum(n, name="enum")

    def visit_Alignas(self, n: c_ast.Alignas) -> str:
        return f"_Alignas({self._visit_expr(n.alignment)})"

    def visit_Enumerator(self, n: c_ast.Enumerator) -> str:
        name = n.name
        if n.attributes:
            name += " " + self._generate_attributes(n.attributes)
        if not n.value:
            return f"{self._make_indent()}{name},\n"
        else:
            return f"{self._make_indent()}{name} = {self._visit_expr(n.value)},\n"

    def visit_FuncDef(self, n: c_ast.FuncDef) -> str:
        decl = self.visit(n.decl)
        self.indent_level = 0
        body = self.visit(n.body)
        if n.param_decls:
            knrdecls = "".join(self._generate_stmt(p) for p in n.param_decls)
            return decl + "\n" + knrdecls + body + "\n"
        else:
            return decl + "\n" + body + "\n"

    def visit_FileAST(self, n: c_ast.FileAST) -> str:
        s = ""
        for ext in self._coalesce_defined_types(n.ext):
            if isinstance(ext, list):
                s += self._visit_decl_group(ext) + ";\n"
                continue
            match ext:
                case c_ast.FuncDef():
                    s += self.visit(ext)
                case c_ast.Pragma():
                    s += self.visit(ext) + "\n"
                case _:
                    s += self.visit(ext) + ";\n"
        return s

    def visit_Compound(self, n: c_ast.Compound) -> str:
        s = self._make_indent() + "{\n"
        self.indent_level += 2
        if n.block_items:
            s += self._generate_body(n.block_items)
        self.indent_level -= 2
        s += self._make_indent() + "}\n"
        return s

    def visit_CompoundLiteral(self, n: c_ast.CompoundLiteral) -> str:
        storage = " ".join(n.storage) + " " if n.storage else ""
        return "(" + storage + self.visit(n.type) + "){" + self.visit(n.init) + "}"

    def visit_EmptyStatement(self, n: c_ast.EmptyStatement) -> str:
        return ";"

    def visit_ParamList(self, n: c_ast.ParamList) -> str:
        return ", ".join(self.visit(param) for param in n.params)

    def visit_Return(self, n: c_ast.Return) -> str:
        s = "return"
        if n.expr:
            s += " " + self._visit_expr(n.expr, allow_comma=True)
        return s + ";"

    def visit_Break(self, n: c_ast.Break) -> str:
        return "break;"

    def visit_Continue(self, n: c_ast.Continue) -> str:
        return "continue;"

    def visit_TernaryOp(self, n: c_ast.TernaryOp) -> str:
        s = "(" + self._visit_expr(n.cond) + ") ? "
        s += "(" + self._visit_expr(n.iftrue) + ") : "
        s += "(" + self._visit_expr(n.iffalse) + ")"
        return s

    def visit_If(self, n: c_ast.If) -> str:
        s = "if ("
        if n.cond:
            s += self._visit_expr(n.cond, allow_comma=True)
        s += ")\n"
        s += self._generate_stmt(n.iftrue, add_indent=True)
        if n.iffalse:
            s += self._make_indent() + "else\n"
            s += self._generate_stmt(n.iffalse, add_indent=True)
        return s

    def visit_For(self, n: c_ast.For) -> str:
        s = "for ("
        if n.init:
            s += self._visit_expr(n.init, allow_comma=True)
        s += ";"
        if n.cond:
            s += " " + self._visit_expr(n.cond, allow_comma=True)
        s += ";"
        if n.next:
            s += " " + self._visit_expr(n.next, allow_comma=True)
        s += ")\n"
        s += self._generate_stmt(n.stmt, add_indent=True)
        return s

    def visit_While(self, n: c_ast.While) -> str:
        s = "while ("
        if n.cond:
            s += self._visit_expr(n.cond, allow_comma=True)
        s += ")\n"
        s += self._generate_stmt(n.stmt, add_indent=True)
        return s

    def visit_DoWhile(self, n: c_ast.DoWhile) -> str:
        s = "do\n"
        s += self._generate_stmt(n.stmt, add_indent=True)
        s += self._make_indent() + "while ("
        if n.cond:
            s += self._visit_expr(n.cond, allow_comma=True)
        s += ");"
        return s

    def visit_StaticAssert(self, n: c_ast.StaticAssert) -> str:
        s = "_Static_assert("
        s += self._visit_expr(n.cond)
        if n.message:
            s += ", "
            s += self.visit(n.message)
        s += ")"
        return s

    def visit_Switch(self, n: c_ast.Switch) -> str:
        s = "switch (" + self._visit_expr(n.cond, allow_comma=True) + ")\n"
        s += self._generate_stmt(n.stmt, add_indent=True)
        return s

    def visit_Case(self, n: c_ast.Case) -> str:
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        s += "case " + self._visit_expr(n.expr) + ":\n"
        return s + self._generate_body(n.stmts or [], add_indent=True)

    def visit_Default(self, n: c_ast.Default) -> str:
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        s += "default:\n"
        return s + self._generate_body(n.stmts or [], add_indent=True)

    def visit_Label(self, n: c_ast.Label) -> str:
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        return s + n.name + ":\n" + self._generate_stmt(n.stmt)

    def visit_Goto(self, n: c_ast.Goto) -> str:
        return "goto " + n.name + ";"

    def visit_EllipsisParam(self, n: c_ast.EllipsisParam) -> str:
        return "..."

    def visit_Struct(self, n: c_ast.Struct) -> str:
        return self._generate_struct_union_enum(n, "struct")

    def visit_Typename(self, n: c_ast.Typename) -> str:
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        return s + self._generate_type(n.type)

    def visit_Union(self, n: c_ast.Union) -> str:
        return self._generate_struct_union_enum(n, "union")

    def visit_ArrayDesignator(self, n: c_ast.ArrayDesignator) -> str:
        return "[" + self._visit_expr(n.expr) + "]"

    def visit_NamedInitializer(self, n: c_ast.NamedInitializer) -> str:
        s = ""
        for name in n.name:
            if isinstance(name, c_ast.ID):
                s += "." + name.name
            else:
                s += self.visit(name)
        s += " = " + self._visit_expr(n.expr)
        return s

    def visit_FuncDecl(self, n: c_ast.FuncDecl) -> str:
        return self._generate_type(n)

    def visit_ArrayDecl(self, n: c_ast.ArrayDecl) -> str:
        return self._generate_type(n, emit_declname=False)

    def visit_TypeDecl(self, n: c_ast.TypeDecl) -> str:
        return self._generate_type(n, emit_declname=False)

    def visit_PtrDecl(self, n: c_ast.PtrDecl) -> str:
        return self._generate_type(n, emit_declname=False)

    def _generate_struct_union_enum(
        self, n: c_ast.Struct | c_ast.Union | c_ast.Enum, name: str
    ) -> str:
        """Generates code for structs, unions, and enums. name should be
        'struct', 'union', or 'enum'.
        """
        if name in ("struct", "union"):
            assert isinstance(n, (c_ast.Struct, c_ast.Union))
            members = n.decls
            body_function = self._generate_member_body
        else:
            assert name == "enum"
            assert isinstance(n, c_ast.Enum)
            members = None if n.values is None else n.values.enumerators
            body_function = self._generate_enum_body
        attributes = (
            self._generate_attributes(n.attributes) + " " if n.attributes else ""
        )
        s = name + " " + attributes + (n.name or "")
        if isinstance(n, c_ast.Enum) and n.underlying_type is not None:
            s = s.rstrip() + " : " + self.visit(n.underlying_type)
        if members is not None:
            # None means no members
            # Empty sequence means an empty list of members
            s += "\n"
            s += self._make_indent()
            self.indent_level += 2
            s += "{\n"
            s += body_function(members)
            self.indent_level -= 2
            s += self._make_indent() + "}"
        return s

    def _generate_body(
        self,
        nodes: list[c_ast.Node],
        add_indent: bool = False,
        block_scope: bool = True,
    ) -> str:
        """Emit statements or members, grouping shared type definitions.

        Callers handle braces and indentation levels; _generate_stmt supplies the
        punctuation for individual statements, declarations, and pragmas.
        """
        indent = self._make_indent()
        if add_indent:
            indent += "  "
        parts: list[str] = []
        for item in self._coalesce_defined_types(nodes, block_scope):
            if isinstance(item, list):
                parts.append(indent + self._visit_decl_group(item) + ";\n")
            else:
                parts.append(self._generate_stmt(item, add_indent=add_indent))
        return "".join(parts)

    def _generate_member_body(self, members: list[c_ast.Node]) -> str:
        # Member names do not hide typedef names, so no extra grouping.
        return self._generate_body(members, block_scope=False)

    def _generate_enum_body(
        self, members: list[c_ast.Enumerator | c_ast.Pragma]
    ) -> str:
        parts = []
        last_enumerator = None
        for member in members:
            if isinstance(member, c_ast.Pragma):
                parts.append(self._generate_stmt(member))
            else:
                last_enumerator = len(parts)
                parts.append(self.visit(member))
        # Remove the comma from the last enumerator, which may be followed by
        # pragmas whose text and newlines must remain intact.
        if last_enumerator is not None:
            parts[last_enumerator] = parts[last_enumerator][:-2] + "\n"
        return "".join(parts)

    def _generate_stmt(self, n: c_ast.Node, add_indent: bool = False) -> str:
        """Generation from a statement node. This method exists as a wrapper
        for individual visit_* methods to handle different treatment of
        some statements in this context.
        """
        if add_indent:
            self.indent_level += 2
        indent = self._make_indent()
        if add_indent:
            self.indent_level -= 2

        match n:
            case (
                c_ast.Decl()
                | c_ast.Assignment()
                | c_ast.Cast()
                | c_ast.UnaryOp()
                | c_ast.BinaryOp()
                | c_ast.TernaryOp()
                | c_ast.FuncCall()
                | c_ast.ArrayRef()
                | c_ast.StructRef()
                | c_ast.Constant()
                | c_ast.ID()
                | c_ast.Typedef()
                | c_ast.ExprList()
                | c_ast.CompoundLiteral()
                | c_ast.GenericSelection()
                | c_ast.StaticAssert()
                | c_ast.AttributeDeclaration()
            ):
                # These visitors leave the semicolon to the enclosing context,
                # so they can also be used in expressions or for clauses.
                return indent + self.visit(n) + ";\n"
            case c_ast.Compound():
                # No extra indentation required before the opening brace of a
                # compound - because it consists of multiple lines it has to
                # compute its own indentation.
                #
                return self.visit(n)
            case c_ast.AttributedStatement():
                return indent + self.visit(n)
            case c_ast.If():
                return indent + self.visit(n)
            case _:
                return indent + self.visit(n) + "\n"

    def _generate_decl(self, n: c_ast.Decl) -> str:
        """Generation from a Decl node."""
        s = self._generate_attributes(n.attributes) + " " if n.attributes else ""
        if n.funcspec:
            s += " ".join(n.funcspec) + " "
        if n.storage:
            s += " ".join(n.storage) + " "
        if n.align:
            s += " ".join(self.visit(align) for align in n.align) + " "
        if isinstance(
            n.type, (c_ast.TypeDecl, c_ast.PtrDecl, c_ast.ArrayDecl, c_ast.FuncDecl)
        ):
            s += self._generate_type(n.type)
        else:
            # Members without declarators carry their specifier directly;
            # their qualifiers have not been copied onto a TypeDecl.
            if n.quals:
                s += " ".join(n.quals) + " "
            s += self._generate_type_specifier(n.type)
        return s

    def _generate_type_specifier(self, n: c_ast.Node) -> str:
        if isinstance(n, c_ast.AttributedType):
            return (
                self._generate_type_specifier(n.type).rstrip()
                + " "
                + self._generate_attributes(n.attributes)
            )
        if isinstance(n, c_ast.Typename) and "_Atomic" in n.quals:
            # A bare _Atomic(T) still has its Typename wrapper. Preserve the
            # specifier syntax, which also keeps atomic pointers unambiguous.
            return "_Atomic(" + self.visit(n) + ")"
        return self._generate_type(n)

    def _generate_type(
        self,
        n: c_ast.Node,
        modifiers: list[c_ast.Node] | None = None,
        emit_declname: bool = True,
        emit_base_type: bool = True,
    ) -> str:
        """Recursive generation from a type node. n is the type node.
        modifiers collects the PtrDecl, ArrayDecl and FuncDecl modifiers
        encountered on the way down to a TypeDecl, to allow proper
        generation from it.
        emit_base_type controls whether the shared type specifier and its
        qualifiers are emitted, independently of the declarator parts.
        """
        if modifiers is None:
            modifiers = []

        # ~ print(n, modifiers)
        match n:
            case c_ast.TypeDecl():
                s = ""
                if emit_base_type:
                    if n.quals:
                        s += " ".join(n.quals) + " "
                    s += self.visit(n.type)

                nstr = n.declname if n.declname and emit_declname else ""
                if n.attributes:
                    nstr += " " + self._generate_attributes(n.attributes)
                # Resolve modifiers.
                # Wrap in parens to distinguish pointer to array and pointer to
                # function syntax.
                #
                for i, modifier in enumerate(modifiers):
                    match modifier:
                        case c_ast.ArrayDecl():
                            if i != 0 and isinstance(modifiers[i - 1], c_ast.PtrDecl):
                                nstr = "(" + nstr + ")"
                            nstr += "["
                            if modifier.dim_quals:
                                nstr += " ".join(modifier.dim_quals) + " "
                            if modifier.dim is not None:
                                nstr += self._visit_expr(modifier.dim)
                            nstr += "]"
                            if modifier.attributes:
                                nstr += " " + self._generate_attributes(
                                    modifier.attributes
                                )
                        case c_ast.FuncDecl():
                            if i != 0 and isinstance(modifiers[i - 1], c_ast.PtrDecl):
                                nstr = "(" + nstr + ")"
                            args = (
                                self.visit(modifier.args)
                                if modifier.args is not None
                                else ""
                            )
                            nstr += "(" + args + ")"
                            if modifier.attributes:
                                nstr += " " + self._generate_attributes(
                                    modifier.attributes
                                )
                        case c_ast.PtrDecl():
                            prefix = "*"
                            if modifier.attributes:
                                prefix += " " + self._generate_attributes(
                                    modifier.attributes
                                )
                            if modifier.quals:
                                prefix += " " + " ".join(modifier.quals)
                            separator = (
                                " "
                                if nstr and (modifier.attributes or modifier.quals)
                                else ""
                            )
                            nstr = prefix + separator + nstr
                if not emit_base_type:
                    return nstr
                if nstr:
                    s = s.rstrip()
                    s += (" " if s else "") + nstr
                return s
            case c_ast.Decl():
                return self._generate_decl(n.type)
            case c_ast.Typename():
                prefix = (
                    self._generate_attributes(n.attributes) + " "
                    if n.attributes
                    else ""
                )
                return prefix + self._generate_type(
                    n.type,
                    emit_declname=emit_declname,
                    emit_base_type=emit_base_type,
                )
            case c_ast.IdentifierType():
                return " ".join(n.names) + " "
            case c_ast.ArrayDecl() | c_ast.PtrDecl() | c_ast.FuncDecl():
                return self._generate_type(
                    n.type,
                    modifiers + [n],
                    emit_declname=emit_declname,
                    emit_base_type=emit_base_type,
                )
            case _:
                return self.visit(n)

    def _parenthesize_if(
        self, n: c_ast.Node, condition: Callable[[c_ast.Node], bool]
    ) -> str:
        """Visits 'n' and returns its string representation, parenthesized
        if the condition function applied to the node returns True.
        """
        s = self._visit_expr(n)
        if condition(n):
            return "(" + s + ")"
        else:
            return s

    def _parenthesize_unless_simple(self, n: c_ast.Node) -> str:
        """Common use case for _parenthesize_if"""
        return self._parenthesize_if(n, lambda d: not self._is_simple_node(d))

    def _is_simple_node(self, n: c_ast.Node) -> bool:
        """Returns True for nodes that are "simple" - i.e. nodes that always
        have higher precedence than operators.
        """
        return isinstance(
            n,
            (
                c_ast.Constant,
                c_ast.ID,
                c_ast.ArrayRef,
                c_ast.StructRef,
                c_ast.FuncCall,
                c_ast.GenericSelection,
            ),
        )
