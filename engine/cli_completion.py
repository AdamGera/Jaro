"""Shell completions from the same argparse tree that validates CLI input."""
import argparse
import os
import sys


SCRIPTS = {
    "bash": """\
_jardctl_complete() {
    local candidate index=$COMP_CWORD word=${COMP_WORDS[COMP_CWORD]-}
    # Bash may split an attached value at "=" even though the CLI takes one argument.
    if (( index > 2 )) && [[ ${COMP_WORDS[index-1]} == = && ${COMP_WORDS[index-2]} == --* ]]; then
        (( index -= 2 ))
        word="${COMP_WORDS[index]}=$word"
    elif (( index > 1 )) && [[ $word == = && ${COMP_WORDS[index-1]} == --* ]]; then
        (( index -= 1 ))
        word="${COMP_WORDS[index]}="
    fi
    COMPREPLY=()
    while IFS= read -r candidate; do
        if [[ $word == --*=* && $2 != "$word" ]]; then
            candidate=${candidate#*=}
        fi
        COMPREPLY+=("$candidate")
    done < <("$1" completions "--query=$word" "${COMP_WORDS[@]:1:index-1}")
}
complete -o default -F _jardctl_complete jardctl
""",
    "zsh": """\
#compdef jardctl
_jardctl() {
    local result
    result=$("${words[1]}" completions "--query=$PREFIX" "${(@)words[2,CURRENT-1]}")
    if [[ -n $result ]]; then
        compadd -Q -- "${(@f)result}"
    else
        _files
    fi
}
if [[ $funcstack[1] == _jardctl ]]; then
    _jardctl "$@"
else
    compdef _jardctl jardctl
fi
""",
    "fish": """\
function __jardctl_complete
    set -l words (commandline -opc)
    set -l prefix (commandline -ct)
    command $words[1] completions "--query=$prefix" $words[2..-1]
end
complete -c jardctl -f -a '(__jardctl_complete)'
""",
    "elvish": """\
set edit:completion:arg-completer[jardctl] = {|_ @args|
    var earlier = $args[..-1]
    var matches = [(e:jardctl completions --query=$args[-1] $@earlier)]
    if (> (count $matches) 0) {
        put $@matches
    } else {
        edit:complete-filename $args[-1]
    }
}
""",
    "powershell": """\
Register-ArgumentCompleter -Native -CommandName jardctl, jardctl.exe -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $earlier = @(foreach ($element in $commandAst.CommandElements | Select-Object -Skip 1) {
        if ($element.Extent.EndOffset -le ($cursorPosition - $wordToComplete.Length)) {
            if ($element -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
                $element.Value
            } else {
                $element.Extent.Text
            }
        }
    })
    & $commandAst.GetCommandName() completions "--query=$wordToComplete" @earlier | ForEach-Object {
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
    }
}
""",
}


def _choices(action):
    return action.choices if action else ()


def candidates(parser, words, prefix):
    """Suggest commands, options or named values at the next token."""
    value = None
    position = 0
    options_enabled = True
    used = set()
    for word in words:
        if value is not None:
            value = None
        elif options_enabled and word == "--":
            options_enabled = False
        elif options_enabled and word.startswith("-") and word != "-":
            name, equals, _ = word.partition("=")
            option = parser._option_string_actions.get(name)
            if option is not None:
                if not isinstance(option, argparse._AppendAction):
                    used.add(option)
                if option.nargs != 0 and not equals:
                    value = option
        else:
            positional = [action for action in parser._actions if not action.option_strings]
            action = positional[position] if position < len(positional) else None
            if isinstance(action, argparse._SubParsersAction) and word in action.choices:
                parser, position = action.choices[word], 0
                used.clear()
            else:
                position += 1

    attached = ""
    if value is not None:
        matches = _choices(value)
    elif options_enabled and prefix.startswith("-"):
        name, equals, rest = prefix.partition("=")
        if equals:
            matches = _choices(parser._option_string_actions.get(name))
            attached, prefix = name + equals, rest
        else:
            matches = (name for name, action in parser._option_string_actions.items() if action not in used)
    else:
        positional = [action for action in parser._actions if not action.option_strings]
        matches = _choices(positional[position]) if position < len(positional) else ()
    return [attached + word for word in matches or () if isinstance(word, str) and word.startswith(prefix)]


def write(text):
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        # A pager or another pipe reader can finish before consuming the script.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
