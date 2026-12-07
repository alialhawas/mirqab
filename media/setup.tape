# Mirqab set-up, recorded with vhs (https://github.com/charmbracelet/vhs). See media/README.md.

Output media/setup.mp4

Require uv

Set Shell "bash"
Set FontFamily "Menlo"
# 154 columns: the widest lines Mirqab prints here (the hypopg suggestion, the store-secrets prompt) then break
# only at spaces. Check with `tput cols` after changing the font size or padding.
Set FontSize 14
Set LineHeight 1.05
Set LetterSpacing 0
Set Width 1280
Set Height 720
Set Padding 10
Set Theme "Catppuccin Mocha"
Set TypingSpeed 55ms
Set WaitTimeout 90s
Set CursorBlink false

Hide
Type "cd ~ && export PS1='$ ' && tput cols > ~/.columns && clear"
Enter
Sleep 500ms
Show

# 1. Install
Type "uv tool install mirqab"
Sleep 400ms
Enter
Wait+Screen /Installed 1 executable/
Sleep 2.5s

# Python compiles the new package on its first start; do that off camera so the welcome appears at once.
Hide
Type "mirqab version >/dev/null && clear"
Enter
Sleep 10s
Show

# 2. First run: the welcome offers to start the set-up
Type "mirqab"
Sleep 400ms
Enter
Wait+Screen /Start set-up now\?/
Sleep 5s
Enter

# 3. mirqab init, step by step
Wait+Screen /\[postgres\] connection\?/
Sleep 1.5s
Type "postgres"
Sleep 300ms
Enter
Wait+Screen /one by one:/
Sleep 2s
Type@15ms "postgresql://mirqab_reader:reader-demo@localhost:55432/shop"
Sleep 300ms
Enter
Wait+Screen /Application roles to review/
Sleep 5s
Enter
Wait+Screen /or \[none\]\? \[bot\]/
Sleep 1.5s
Type "none"
Sleep 300ms
Enter
Wait+Screen /\[anthropic\]:/
Sleep 2.5s
Type "none"
Sleep 300ms
Enter
Wait+Screen /on a staging database\?/
Sleep 2s
Type "n"
Sleep 300ms
Enter
Wait+Screen /Review period in days/
Sleep 1.5s
Enter
Wait+Screen /environment variable instead/
Sleep 2s
Enter
Wait+Screen /see where you stand/
Sleep 6s
Ctrl+L

# 4. Check, snapshot, status
Type "mirqab check"
Sleep 400ms
Enter
Wait+Screen /Staging trial +not configured/
Sleep 4s
Ctrl+L
Type "mirqab snapshot"
Sleep 400ms
Enter
Wait+Screen /Stored snapshot/
Sleep 2s
Type "mirqab status"
Sleep 400ms
Enter
Wait+Screen /Last review/
Sleep 5s
Ctrl+L

# 5. A dry run: the review it would post, nothing sent
Type "mirqab run --dry-run | head -n 25"
Sleep 400ms
Enter
Wait+Screen /Foreign keys without an index/
Sleep 10s
Ctrl+L

# 6. The daily snapshot
Type "mirqab schedule | head -n 5 | cut -c 1-154"
Sleep 400ms
Enter
Wait+Screen /604800/
Sleep 6s
