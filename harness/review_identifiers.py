"""Match explicit code names in a review sentence to its own source excerpts."""
from functools import lru_cache
from pathlib import PurePosixPath
import re


_NAME = r'(?:[^\W\d]|\$)[\w$]*'
_ACCESS = r'(?:\?\.|\.|::|->)'
_QUALIFIED = rf'{_NAME}(?:{_ACCESS}{_NAME})*'
_ARGUMENTS = rf'(?:\.\.\.|…|{_QUALIFIED}(?:\s*,\s*{_QUALIFIED})*)?'
_REFERENCE = re.compile(rf'({_QUALIFIED})(?:\(\s*({_ARGUMENTS})\s*\))?')
_CODE_SPAN = re.compile(r'`([^`\n]+)`')
_QUOTED = r"""(?P<q>'''|\"\"\"|['"`])(?P<body>(?:\\[\s\S]|(?!(?P=q))[^\\])*)(?:(?P=q)|\Z)"""


@lru_cache(maxsize=8)
def _lexemes(suffix):
    if suffix in ('.py', '.yaml', '.yml', '.toml'):
        comments = r'\#[^\n]*'
    elif suffix == '.sql':
        comments = r'--[^\n]*|/\*[\s\S]*?(?:\*/|\Z)'
    elif suffix == '.css':
        comments = r'/\*[\s\S]*?(?:\*/|\Z)'
    else:
        comments = r'//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)'
        if suffix == '.html':
            comments = r'<!--[\s\S]*?(?:-->|\Z)|' + comments
    return re.compile(comments + '|' + _QUOTED)


def _normalized_code(unit, keep_strings):
    text = unit['text']
    suffix = PurePosixPath(unit.get('path', '')).suffix.lower()
    if suffix in ('.md', '.txt'):
        return text

    def replace(match):
        # An exact quoted identifier can be program data (e.g. a JSON key).
        # Names buried in diagnostic prose or neighboring comments are not code.
        body = match.group('body')
        if body is not None and len(match.group('q')) == 1 and (keep_strings or re.fullmatch(_NAME, body)):
            return match.group()
        return ' '

    code = _lexemes(suffix).sub(replace, text)
    # A paged excerpt can begin inside a multiline comment. An orphaned
    # closing delimiter on its own line belongs to the text before it.
    if suffix not in ('.py', '.yaml', '.yml', '.toml'):
        closer = r'\*/|-->' if suffix == '.html' else r'\*/'
        code = re.split(r'(?m)^[ \t]*(?:' + closer + ')', code)[-1]
    return code


def _implementation_text(unit):
    return _normalized_code(unit, keep_strings=False)


def code_without_comments(unit):
    """Keep program literals available for checking observable outputs."""
    return _normalized_code(unit, keep_strings=True)


def _source_spelling(name):
    parts = re.split(f'({_ACCESS})', name)
    for i, part in enumerate(parts):
        if i % 2:
            operator = r'\??\.' if part in ('.', '?.') else re.escape(part)
            parts[i] = r'\s*' + operator + r'\s*'
        else:
            parts[i] = re.escape(part)
    return ''.join(parts)


def cited_names_present(row, evidence):
    """Name presence is necessary for an explicit reference. The reviewer still checks meaning."""
    references = [_REFERENCE.fullmatch(span.strip()) for span in _CODE_SPAN.findall(row['text'])]
    if not any(references):
        return True
    cited = [evidence[eid] for eid in row['sources'] if eid in evidence]
    implementations = [_implementation_text(unit) for unit in cited]
    for reference in references:
        if not reference:
            continue  # Expressions, literals and prose are judged by the semantic reviewer.
        name, arguments = reference.groups()
        if arguments is None and '.' in name and any(unit.get('path', '').rsplit('/', 1)[-1] == name
                                                     for unit in cited):
            continue
        spelling = r'(?<![\w$])' + _source_spelling(name) + r'(?![\w$])'
        if arguments is not None:
            spelling += r'\s*\('
            if arguments not in ('', '...', '…'):
                names = (_source_spelling(arg.strip()) for arg in arguments.split(','))
                spelling += r'\s*' + r'\s*,\s*'.join(names) + r'\s*\)'
        pattern = re.compile(spelling)
        if not any(pattern.search(text) for text in implementations):
            return False
    return True


_MEMBER_KIND = r'(?:field|property|attribute|method|member)'
_OWNER_KIND = r'(?:interface|class|struct|type)'
_MEMBER = rf'`(?P<member>{_NAME})`'
_OWNER = rf'`(?P<owner>{_NAME})`'
_BELONGS = (r'\s+(?:(?:is\s+(?:still\s+)?(?:defined|declared|used|present)|'
            r'(?:should|must)\s+be\s+removed)\s+)?(?:of|in|within|from|on|belongs to)\s+(?:the\s+)?')
_RELATIONS = [
    re.compile(member + _BELONGS + owner, re.I)
    for member in (rf'{_MEMBER}\s+{_MEMBER_KIND}', rf'{_MEMBER_KIND}\s+{_MEMBER}')
    for owner in (rf'{_OWNER_KIND}\s+{_OWNER}', rf'{_OWNER}(?:\s+{_OWNER_KIND})?')
] + [re.compile(rf'{_OWNER}(?:\s+{_OWNER_KIND})?\s+(?:declares|defines|contains|has)\s+'
                rf'(?:(?:a|an|the)\s+)?(?:{_MEMBER_KIND}\s+)?{_MEMBER}', re.I)]
_PROPOSED = re.compile(r'\b(?:add|introduce|create|propose)\s+(?:(?:a|an|new|optional)\s+)*$', re.I)
_MODIFIERS = r'(?:(?:public|private|protected|readonly|static|abstract|override|async|final)\s+)*'


def _declares(code, owner, member):
    # Keep only the direct body of the named declaration. A window can start
    # among members of a previous declaration or end before the closing brace.
    declaration = re.compile(r'\b(?:interface|class|struct|type)\s+' + re.escape(owner)
                             + r'(?![\w$])[^;{}\n]{0,250}\s*\{')
    name = re.escape(member)
    declaration_member = re.compile(r'(?:^|[;,\n}])\s*' + _MODIFIERS + r'(?:' + name
                                    + r'|["\']' + name + r'["\'])\s*\??\s*[:=(]')
    for start in declaration.finditer(code):
        body, depth = [], 1
        for char in code[start.end():]:
            if char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if not depth:
                    break
            if depth == 1:
                body.append(char)
        if declaration_member.search(''.join(body)):
            return True

    # Python annotated attributes and methods are indented directly under the class.
    python_class = re.compile(r'(?m)^(?P<indent>[ \t]*)class\s+' + re.escape(owner)
                              + r'(?:\([^\n]*\))?\s*:[ \t]*$')
    for start in python_class.finditer(code):
        indent = None
        for line in code[start.end():].splitlines():
            text = line.lstrip()
            if not text:
                continue
            level = len(line) - len(text)
            if level <= len(start['indent']):
                break
            if indent is None:
                indent = level
            if level == indent and re.match(r'(?:(?:async\s+)?def\s+' + name + r'\s*\(|'
                                             + name + r'\s*[:=])', text):
                return True
    return False


_ACRONYM = r'[A-Z][A-Z0-9]{1,9}'
_WORD = r"[A-Za-z]+(?:[-'][A-Za-z]+)*"
_LONG_FORM = rf'{_WORD}(?:\s+{_WORD}){{1,9}}'
_CONNECTORS = {'of', 'and', 'for', 'in', 'on', 'the', 'to', 'as', 'a', 'or'}


def _long_form(short, words):
    main = [word for word in words if word.casefold() not in _CONNECTORS]
    return len(main) >= 2 and (all(word[0].isupper() for word in main)
                               or ''.join(word[0].upper() for word in main) == short)


def _expansions(text):
    for short, long in re.findall(rf'\b({_ACRONYM})\s*\(({_LONG_FORM})\)', text):
        if _long_form(short, long.split()):
            yield long
    for match in re.finditer(rf'\(({_ACRONYM})\)', text):
        before = re.search(rf'({_LONG_FORM})\s*$', text[:match.start()])
        if not before:
            continue
        words = before[1].split()
        candidates = []
        for i, word in enumerate(words[:-1]):
            if word.casefold() in _CONNECTORS or not _long_form(match[1], words[i:]):
                continue
            words_from_here = words[i:]
            initials = ''.join(w[0].upper() for w in words_from_here if w.casefold() not in _CONNECTORS)
            candidates.append((initials == match[1], ' '.join(words_from_here)))
        if candidates:
            # Initials locate the likely left boundary; the cited text must still name the expansion.
            yield max(candidates, key=lambda item: item[0])[1]


def cited_relationships_present(row, evidence):
    """Check explicit ownership and parenthetical expansions against this sentence's citations."""
    units = [evidence[eid] for eid in row['sources'] if eid in evidence]
    for relation in _RELATIONS:
        for match in relation.finditer(row['text']):
            if _PROPOSED.search(row['text'][:match.start()]):
                continue
            if not any(_declares(_implementation_text(unit), match['owner'], match['member']) for unit in units):
                return False
    for expansion in _expansions(row['text'].replace('`', '')):
        phrase = r'(?<!\w)' + r'\s+'.join(map(re.escape, expansion.split())) + r'(?!\w)'
        if not any(re.search(phrase, unit['text'], re.I) for unit in units):
            return False
    return True
