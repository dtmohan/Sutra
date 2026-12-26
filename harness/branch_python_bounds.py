"""Conservative shape checks for the bounded two-function Python branch probe.

Admit integer arithmetic and iterations over bounded vectors of input integers.
In particular, Python's overloaded arithmetic cannot allocate repeated strings
or lists. No project functions are evaluated here.
"""
import ast
from context_manager import InvalidUpdate

INT = frozenset({'int'})
VECTOR = frozenset({'int_vector'})
PAIRS = frozenset({'paired_vectors'})
NUMERIC = {'int', 'NoneType', 'bool'}


def require(condition, message):
    if not condition:
        raise InvalidUpdate('Branch resource bounds: ' + message)


def _kind(value):
    if isinstance(value, list):
        require(len(value) <= 128 and all(type(v) is int for v in value), 'expected a bounded vector of integers')
        return VECTOR
    if isinstance(value, dict):
        require(all(type(v) in {int, bool, str, type(None)} for v in value.values()), 'expected scalar mapping values')
        return frozenset({'mapping'})
    return frozenset({type(value).__name__})


def check_input_bounds(caller, leaf, inputs):
    """Follow types through both functions without computing either return value."""
    mapping_values = frozenset(type(v).__name__ for row in inputs for arg in row
                               if isinstance(arg, dict) for v in arg.values()) | {'NoneType'}
    caller_args = caller.args.posonlyargs + caller.args.args
    require(all(len(row) == len(caller_args) for row in inputs), 'caller arity differs from the question')
    small_args = {a.arg for i, a in enumerate(caller_args) if all(type(row[i]) is int and
                 abs(row[i]) <= 1024 for row in inputs)}
    small_args -= {n.id for n in ast.walk(caller) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}

    def function(fn, arg_types):
        params = fn.args.posonlyargs + fn.args.args
        require(len(params) == len(arg_types), 'leaf arity differs from its call site')
        returns = set()

        def arithmetic(op, left, right, nodes):
            require(left <= NUMERIC and right <= NUMERIC, 'only scalar integer arithmetic is supported')
            if isinstance(op, ast.Mult):
                require(any(isinstance(n, ast.Constant) and type(n.value) is int and abs(n.value) <= 1024
                            or fn is caller and isinstance(n, ast.Name) and n.id in small_args
                            for n in nodes), 'multiplication requires one bounded scalar factor')
            return INT

        def expr(n, env):
            if isinstance(n, ast.Constant):
                return _kind(n.value)
            if isinstance(n, ast.Name):
                require(n.id in env, 'expected a scoped scalar or vector')
                return env[n.id]
            if isinstance(n, ast.BinOp):
                return arithmetic(n.op, expr(n.left, env), expr(n.right, env), (n.left, n.right))
            if isinstance(n, ast.UnaryOp):
                value = expr(n.operand, env)
                require(isinstance(n.op, ast.Not) or value <= NUMERIC, 'non-numeric unary operation')
                return INT
            if isinstance(n, ast.Compare):
                for part in [n.left, *n.comparators]:
                    expr(part, env)
                return frozenset({'bool'})
            if isinstance(n, ast.BoolOp):
                return frozenset().union(*(expr(v, env) for v in n.values))
            if isinstance(n, ast.IfExp):
                expr(n.test, env)
                return expr(n.body, env) | expr(n.orelse, env)
            if isinstance(n, ast.Subscript):
                require(expr(n.value, env) == VECTOR, 'only bounded input vectors can be indexed')
                if isinstance(n.slice, ast.Slice):
                    for index in (n.slice.lower, n.slice.upper, n.slice.step):
                        if index:
                            require(expr(index, env) <= NUMERIC, 'expected integer slice bound')
                    return VECTOR
                require(expr(n.slice, env) <= NUMERIC, 'expected integer index')
                return INT
            if isinstance(n, (ast.ListComp, ast.GeneratorExp)):
                require(len(n.generators) == 1, 'only a single bounded iterator is supported')
                g = n.generators[0]
                local = dict(env)
                bind(g.target, expr(g.iter, env), local)
                for pred in g.ifs:
                    expr(pred, local)
                require(expr(n.elt, local) == INT, 'comprehension must yield integers')
                return VECTOR
            if isinstance(n, ast.Call):
                args = [expr(a, env) for a in n.args]
                kw = {k.arg: expr(k.value, env) for k in n.keywords}
                name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                if fn is caller and name == leaf.name and (isinstance(n.func, ast.Name) or
                        isinstance(n.func.value, ast.Name) and n.func.value.id not in env):
                    require(not kw, 'only positional leaf calls are supported')
                    return function(leaf, args)
                if isinstance(n.func, ast.Attribute) and name == 'get':
                    require(expr(n.func.value, env) == {'mapping'} and 1 <= len(args) <= 2 and not kw,
                            'get requires an input mapping and literal-compatible arguments')
                    return mapping_values | (args[1] if len(args) == 2 else set())
                if name == 'zip':
                    require(args == [VECTOR, VECTOR] and not kw, 'zip requires two bounded input vectors')
                    return PAIRS
                if name in ('max', 'min', 'sum'):
                    require((args == [VECTOR] or args and all(a <= NUMERIC for a in args)) and
                            all(k == 'default' and v <= NUMERIC for k, v in kw.items()), 'expected integer reduction')
                    return INT
                require(name in ('abs', 'len') and len(args) == 1 and not kw, 'unsupported bounded function')
                return INT
            raise InvalidUpdate('Unsupported expression in branch resource check: ' + type(n).__name__)

        def bind(target, iterable, env):
            if isinstance(target, ast.Name) and iterable == VECTOR:
                env[target.id] = INT
            else:
                require(isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == 2 and
                        all(isinstance(e, ast.Name) for e in target.elts) and iterable == PAIRS,
                        'expected iteration over a bounded vector or paired vectors')
                env.update({e.id: INT for e in target.elts})

        def body(statements, env):
            for n in statements:
                if isinstance(n, ast.Return):
                    returns.update(expr(n.value, env))
                elif isinstance(n, ast.Assign):
                    require(len(n.targets) == 1 and isinstance(n.targets[0], ast.Name), 'expected a single local target')
                    env[n.targets[0].id] = expr(n.value, env)
                elif isinstance(n, ast.AugAssign):
                    require(isinstance(n.target, ast.Name), 'expected a local accumulator')
                    env[n.target.id] = arithmetic(n.op, expr(n.target, env), expr(n.value, env), (n.target, n.value))
                elif isinstance(n, ast.If):
                    expr(n.test, env)
                    yes, no = dict(env), dict(env)
                    body(n.body, yes)
                    body(n.orelse, no)
                    env.update({k: yes.get(k, set()) | no.get(k, set()) for k in set(yes) | set(no)})
                elif isinstance(n, ast.For):
                    require(not n.orelse and all(isinstance(s, ast.AugAssign) and isinstance(s.op, ast.Add)
                            for s in n.body), 'only bounded loops with scalar accumulation are supported')
                    once = dict(env)
                    bind(n.target, expr(n.iter, env), once)
                    body(n.body, once)
                    env.update({k: env.get(k, set()) | v for k,v in once.items()})
                else:
                    raise InvalidUpdate('Unsupported statement in branch resource check: ' + type(n).__name__)
        body(fn.body, {p.arg: t for p,t in zip(params, arg_types)})
        return frozenset(returns if fn.body and isinstance(fn.body[-1], ast.Return) else returns | {'NoneType'})

    for row in inputs:
        function(caller, [_kind(v) for v in row])
