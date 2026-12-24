# Prints a variable of the including Makefile: make -f Makefile -f print.mk print-VAR
print-%: ; @echo $($*)
