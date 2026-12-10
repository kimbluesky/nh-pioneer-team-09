"""A bounded Pine v6 interpreter. The AST is inspected and never executed."""
import ast
import math
import operator
import re
from dataclasses import dataclass
from statistics import pstdev

if __package__:
    from . import nh_indicators as nh
else:
    import nh_indicators as nh


class PineError(ValueError):
    pass


def require(test, message):
    if not test:
        raise PineError(message)


def literal(node):
    require(isinstance(node, ast.Constant), "리터럴이 필요합니다.")
    return node.value


def integer(value, low, high):
    require(type(value) is int and low <= value <= high, f"{low}~{high} 사이 정수가 필요합니다.")
    return value


def fn(node):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id + "." + node.attr
    if isinstance(node, ast.Name):
        return node.id
    raise PineError("지원하지 않는 함수 호출입니다.")


def kwargs(call):
    out = {k.arg: k.value for k in call.keywords}
    require(None not in out and len(out) == len(call.keywords), "중복되거나 지원하지 않는 인자입니다.")
    return out


def clean(line):
    # Pine comments inside a quoted strategy title are literal text.
    quote = None
    for i, ch in enumerate(line):
        if ch in ("'", '"') and (i == 0 or line[i-1] != "\\"):
            quote = None if ch == quote else (quote or ch)
        if quote is None and line[i:i+2] == "//":
            return line[:i].rstrip()
    return line.rstrip()


@dataclass
class Rule:
    expr: str
    name: str
    side: int
    qty: int | list
    mask: list
    quantity_expr: str = "0"

    def lots_at(self, bar):
        return self.qty[bar] if isinstance(self.qty, list) else self.qty


@dataclass
class Plan:
    title: str
    rules: list
    brackets: dict
    inputs: dict
    indicators: dict

    def export(self, source):
        source="\n".join(line for line in source.splitlines() if not re.fullmatch(r'plot\(\(.+\) \? 1 : 0, "BR_\d+", display=display\.data_window\)',line.strip()))
        return source.rstrip() + "\n" + "\n".join(
            f'plot(({r.expr}) ? 1 : 0, "BR_{i}", display=display.data_window)'
            for i, r in enumerate(self.rules, 1)) + "\n"


OPS = {ast.Add:operator.add, ast.Sub:operator.sub, ast.Mult:operator.mul,
       ast.Div:lambda a,b: a/b if b else None, ast.Gt:operator.gt, ast.Lt:operator.lt,
       ast.GtE:operator.ge, ast.LtE:operator.le, ast.Eq:operator.eq, ast.NotEq:operator.ne}


class Reader:
    def __init__(self, bars, point_value):
        self.bars = bars
        self.point_value = point_value
        self.n = len(bars)
        self.env = {name:[getattr(b, name) for b in bars] for name in ("open","low","high","close","volume")}
        self.inputs = {}

    def series(self, value):
        return value if isinstance(value,list) else [value]*self.n

    def expr(self, node):
        if isinstance(node, ast.Attribute) and fn(node) == "syminfo.pointvalue":
            require(self.point_value is not None, "계약 승수를 확인할 종목이 필요합니다.")
            return self.point_value
        if isinstance(node,ast.Name):
            if node.id not in self.env:
                raise PineError(f"지원하지 않는 변수 {node.id}")
            return self.env[node.id]
        if isinstance(node,ast.Constant):
            v = node.value
            require(type(v) in (float,int) and abs(v) < 1e12, "유한한 수치만 지원합니다.")
            return v
        if isinstance(node,ast.Subscript):
            lag = integer(literal(node.slice),0,500)
            v = self.series(self.expr(node.value))
            return ([None]*lag + v)[:self.n]
        if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.USub,ast.Not)):
            v = self.expr(node.operand)
            if isinstance(node.op,ast.Not):
                require(all(x is None or type(x) is bool for x in self.series(v)),"not 연산자에는 조건식이 필요합니다.")
            f = operator.not_ if isinstance(node.op,ast.Not) else operator.neg
            return [None if x is None else f(x) for x in v] if isinstance(v,list) else f(v)
        if isinstance(node,ast.BoolOp):
            vals = [self.series(self.expr(item)) for item in node.values]
            require(all(all(x is None or type(x) is bool for x in v) for v in vals), "논리식에는 조건이 필요합니다.")
            combine = all if isinstance(node.op,ast.And) else any
            return [combine(row) for row in zip(*vals)]
        if isinstance(node,(ast.Compare,ast.BinOp)):
            if isinstance(node,ast.Compare):
                require(len(node.ops)==1, "비교는 한 번씩 작성하세요.")
                op, a, b = type(node.ops[0]), node.left, node.comparators[0]
            else:
                op, a, b = type(node.op), node.left, node.right
            require(op in OPS, "지원하지 않는 연산자입니다.")
            x, y = self.expr(a), self.expr(b)
            def calc(l,r):
                if l is None or r is None:
                    return False if isinstance(node,ast.Compare) else None
                if isinstance(node,ast.Compare):
                    l,r = round(l,9),round(r,9)
                result = OPS[op](l,r)
                require(result is None or math.isfinite(result), "수치 범위를 초과했습니다.")
                return result
            if not isinstance(x,list) and not isinstance(y,list):
                return calc(x,y)
            return [calc(l,r) for l,r in zip(self.series(x),self.series(y))]
        require(isinstance(node,ast.Call), "지원하지 않는 Pine 표현식입니다.")
        name = fn(node.func)
        kw = kwargs(node)
        if name in ("math.floor", "math.min"):
            require(not kw and len(node.args) == (1 if name == "math.floor" else 2), "수량 수식 인자를 확인하세요.")
            args = [self.expr(arg) for arg in node.args]
            op = math.floor if name == "math.floor" else min
            if not any(isinstance(a, list) for a in args):
                return None if None in args else op(*args)
            return [None if None in group else op(*group) for group in zip(*(self.series(a) for a in args))]
        if name in ("input.int","input.float"):
            require(1 <= len(node.args) <= 2 and set(kw)<= {"title","minval","maxval"}, "input 인자를 확인하세요.")
            v = self.expr(node.args[0])
            require(type(v) in (int,float) and (name!="input.int" or type(v) is int), "input 기본값 자료형 오류")
            if len(node.args)==2:
                require(isinstance(literal(node.args[1]),str) and "title" not in kw,"input 제목 오류")
            if "title" in kw:
                require(isinstance(literal(kw["title"]),str),"input 제목 오류")
            for k in ("minval","maxval"):
                if k in kw:
                    b = self.expr(kw[k])
                    require(type(b) in (int,float) and (v>=b if k=="minval" else v<=b), "input 범위 오류")
            return v
        arity = {"ta.ema":2,"ta.sma":2,"ta.rsi":2,"ta.stdev":2,"ta.highest":2,
                 "ta.lowest":2,"ta.atr":1,"ta.crossover":2,"ta.crossunder":2}
        require(name in arity and len(node.args)==arity.get(name) and not kw, f"미지원 함수 또는 인자 {name}")
        args = [self.expr(arg) for arg in node.args]
        if name in ("ta.crossover","ta.crossunder"):
            a,b = map(self.series,args)
            a,b=([None if x is None else round(x,9) for x in seq] for seq in (a,b))
            def cross(i):
                if not i or None in (a[i],b[i],a[i-1],b[i-1]):
                    return False
                return (a[i]>b[i] and a[i-1]<=b[i-1]) if name=="ta.crossover" else (a[i]<b[i] and a[i-1]>=b[i-1])
            return [cross(i) for i in range(self.n)]
        n = integer(args[-1],1,500)
        if name=="ta.atr":
            return nh.atr(self.bars,n)
        data = self.series(args[0])
        require(None not in data, "결측치가 있는 지표를 다시 평활하는 식은 지원하지 않습니다.")
        if name=="ta.ema":
            acc, out = data[0], []
            for x in data:
                acc += 2/(n+1)*(x-acc)
                out.append(acc)
            return out
        if name=="ta.sma":
            return nh.sma(data,n)
        if name=="ta.rsi":
            return nh.rsi(data,n)
        f = {"ta.highest":max,"ta.lowest":min,"ta.stdev":pstdev}[name]
        return [f(data[i-n+1:i+1]) if i>=n-1 else None for i in range(self.n)]


def expression(text):
    tree = ast.parse(text,mode="eval").body
    require(sum(1 for _ in ast.walk(tree)) <= 100, "표현식이 너무 복잡합니다.")
    return tree


def compile_pine(source, bars, point_value=None):
    require(bool(source.strip()) and 0 < len(source) <= 20000 and len(source.splitlines())<=180, "전략 크기 제한을 확인하세요.")
    require(source.lstrip().splitlines()[0].strip()=="//@version=6" and bars, "Pine v6 선언과 입력 봉이 필요합니다.")
    reader = Reader(bars, point_value)
    title, guard, rules, brackets, indicators = None, None, [], {}, {}
    for line_no, original in enumerate(source.splitlines(),1):
        raw = clean(original)
        if not raw.strip():
            continue
        s = raw.strip()
        try:
            nested = raw != raw.lstrip()
            if not nested:
                require(not guard or guard[2], "if 아래 주문문이 필요합니다.")
                guard = None
            if s.startswith("if ") and not nested:
                require(title is not None, "strategy 선언이 필요합니다.")
                ex = s[3:].strip()
                mask = reader.series(reader.expr(expression(ex)))
                require(all(type(x) is bool or x is None for x in mask), "if 조건은 논리값이어야 합니다.")
                guard = [ex,mask,False]
                continue
            unpack = re.fullmatch(r"\[(\w+),\s*(\w+),\s*(\w+)\]\s*=\s*(ta\.bb\(.+\))",s)
            if unpack and not nested and title is not None:
                base, upper, lower, expr = unpack.groups()
                cols=(base,upper,lower)
                require(len(set(cols))==3 and all(c.isidentifier() and c not in reader.env for c in cols),"밴드 변수명이 중복됩니다.")
                call=expression(expr)
                require(isinstance(call,ast.Call) and len(call.args)==3 and not call.keywords,"ta.bb 인자 오류")
                values,n,k=[reader.expr(v) for v in call.args]
                seq=reader.series(values)
                require(None not in seq and type(k) in (int,float) and k>0,"ta.bb 입력 자료형 오류")
                hi,mid,lo=nh.bollinger(seq,integer(n,1,500),k)
                reader.env.update(zip(cols,(mid,hi,lo)))
                indicators.update(zip(cols,(mid,hi,lo)))
                continue
            match = re.fullmatch(r"([A-Za-z_]\w*)\s*=\s*(.+)",s)
            if match and not nested and title is not None:
                var, rhs = match.groups()
                require(var not in reader.env and var not in {"strategy","ta","input","true","false","if","else","for","na","var","plot"}, f"중복 또는 예약 변수 {var}")
                result = reader.expr(expression(rhs))
                reader.env[var] = result
                if rhs.startswith("input."):
                    reader.inputs[var] = result
                elif isinstance(result,list) and not any(type(x) is bool for x in result):
                    indicators[var] = result
                continue
            # Only our exact export annotations are allowed through as display-only statements.
            if not nested and re.fullmatch(r'plot\(\((.+)\) \? 1 : 0, "BR_(\d+)", display=display\.data_window\)',s):
                rule_expr, index = re.fullmatch(r'plot\(\((.+)\) \? 1 : 0, "BR_(\d+)", display=display\.data_window\)',s).groups()
                require(1<=int(index)<=len(rules) and rules[int(index)-1].expr==rule_expr, "비교용 plot 조건 불일치")
                continue
            call = expression(s)
            require(isinstance(call,ast.Call), "지원하지 않는 문장입니다.")
            name, kw = fn(call.func), kwargs(call)
            if name=="strategy" and not nested and title is None:
                require(len(call.args)==1 and set(kw)<= {"overlay","pyramiding","process_orders_on_close"}, "strategy 옵션을 확인하세요.")
                for k,v in kw.items():
                    require(ast.unparse(v) in ({"true","false"} if k=="overlay" else {"0"} if k=="pyramiding" else {"false"}), f"미지원 설정 {k}")
                title = literal(call.args[0])
                require(isinstance(title,str) and title.strip(), "전략 이름이 필요합니다.")
                continue
            require(title is not None, "strategy 선언이 필요합니다.")
            if name=="plot" and not nested:
                require(1<=len(call.args)<=2 and set(kw)<={"title","color","linewidth"},"plot 인자를 확인하세요.")
                reader.expr(call.args[0])
                if len(call.args)==2:
                    require(isinstance(literal(call.args[1]),str) and "title" not in kw,"plot 제목 오류")
                if "title" in kw:
                    require(isinstance(literal(kw["title"]),str),"plot 제목 오류")
                if "color" in kw:
                    require(fn(kw["color"]).startswith("color."),"plot에는 기본 color 색상을 사용하세요.")
                if "linewidth" in kw:
                    integer(literal(kw["linewidth"]),1,10)
                continue
            if name=="strategy.exit" and not nested:
                require(len(call.args)==2 and set(kw)=={"loss","profit"}, "exit은 진입 ID와 정수 loss, profit 틱을 사용하세요.")
                exit_id, entry = map(literal,call.args)
                require(isinstance(exit_id,str) and isinstance(entry,str) and entry not in brackets, "중복 또는 잘못된 exit ID")
                brackets[entry] = {k:integer(reader.expr(v),1,100000) for k,v in kw.items()}
                continue
            require(nested and guard and not guard[2], "if 블록 하나에 주문 한 개를 작성하세요.")
            require(name in ("strategy.entry","strategy.close"), f"지원하지 않는 주문 {name}")
            require(len(call.args)==(2 if name.endswith("entry") else 1), "주문 인자를 확인하세요.")
            entry = literal(call.args[0])
            require(isinstance(entry,str) and 0<len(entry)<=80,"주문 ID가 필요합니다.")
            side, qty = 0, 0
            if name.endswith("entry"):
                direction = fn(call.args[1])
                require(direction in ("strategy.long","strategy.short") and set(kw)<= {"qty"}, "entry 방향 또는 인자 오류")
                side = 1 if direction=="strategy.long" else -1
                qty = reader.expr(kw["qty"]) if "qty" in kw else 1
                if isinstance(qty,list):
                    for active, size in zip(guard[1], qty):
                        if active:
                            integer(size,1,100)
                else:
                    integer(qty,1,100)
            else:
                require(not kw, "close 인자를 확인하세요.")
            quantity_expr = ast.get_source_segment(s,kw["qty"]) if "qty" in kw else ("1" if side else "0")
            rules.append(Rule(guard[0],entry,side,qty,guard[1],quantity_expr))
            guard[2] = True
        except (ValueError,TypeError,SyntaxError,OverflowError,RecursionError) as exc:
            raise PineError(f"{line_no}행 · {exc}") from None
    require(not guard or guard[2], "마지막 if 아래 주문문이 필요합니다.")
    ids = {r.name for r in rules if r.side}
    require(title and ids and all(r.name in ids for r in rules) and set(brackets)<=ids, "진입 ID와 청산 ID를 확인하세요.")
    for i in range(len(bars)):
        require(sum(bool(r.mask[i]) for r in rules)<=1, "같은 봉에 복수 주문 조건이 발생했습니다.")
    return Plan(title,rules,brackets,reader.inputs,indicators)
