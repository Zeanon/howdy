#!/bin/sh
# Writes the default config into the source of a program, so that config.ini is the one place the
# default values are in:
#   embed-config.sh <config.ini> <default_config.hh | default_config.py>
set -eu

case "$2" in
	*.py)
		{
			echo '# Generated from assets/config/config.ini, do not edit'
			printf 'DEFAULT_CONFIG = r"""'
			cat -- "$1"
			echo '"""'
		} > "$2"
		;;
	*)
		{
			echo '// Generated from assets/config/config.ini, do not edit'
			echo '#pragma once'
			echo
			echo '#include <string_view>'
			echo
			echo 'namespace howdy {'
			echo
			printf 'inline constexpr std::string_view DEFAULT_CONFIG = R"HOWDY('
			cat -- "$1"
			echo ')HOWDY";'
			echo
			echo '} // namespace howdy'
		} > "$2"
		;;
esac
