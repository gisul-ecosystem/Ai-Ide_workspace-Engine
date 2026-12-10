# Switches this shell to another installed JDK:  . use-java 17   (or 21, the default)
# Must be sourced ("." or "source") so the change applies to the current terminal.
case "${1:-}" in
  17) export JAVA_HOME=/usr/lib/jvm/temurin-17 ;;
  21) export JAVA_HOME=/opt/java/openjdk ;;
  *) echo "usage: . use-java 17|21"; return 1 2>/dev/null || exit 1 ;;
esac
export PATH="$JAVA_HOME/bin:$(printf %s "$PATH" | tr ':' '\n' | grep -v -e '^/opt/java/openjdk/bin$' -e '^/usr/lib/jvm/temurin-17/bin$' | paste -sd:)"
java -version 2>&1 | head -1
