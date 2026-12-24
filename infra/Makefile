# One way to deploy, whatever is underneath:
#   make -C infra validate TARGET=selfhosted
# Each goal runs infra/<target>/run.sh <goal>. Targets never share state, so
# changing TARGET cannot touch what another one is running.

TARGETS := aws cloudflare selfhosted
GOALS := init validate plan deploy destroy output status
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))

.DEFAULT_GOAL := help
.PHONY: help check $(GOALS)

help:
	@echo 'Usage: make -C infra <goal> TARGET=<target>'
	@echo '  goals:   $(GOALS)'
	@echo '  targets: $(TARGETS)'

# Compared whole, so nothing but one of the three names reaches the shell.
ifneq ($(filter-out help,$(MAKECMDGOALS)),)
ifeq ($(strip $(TARGET)),)
$(error TARGET is required: one of $(TARGETS))
endif
ifneq ($(words $(TARGET)),1)
$(error TARGET must be one of: $(TARGETS))
endif
ifeq ($(filter $(TARGETS),$(TARGET)),)
$(error TARGET must be one of: $(TARGETS))
endif
endif

check:
	@test -f '$(HERE)$(TARGET)/run.sh' || { echo 'infra/$(TARGET)/run.sh does not exist' >&2; exit 1; }

init validate plan deploy output status: check
	@bash '$(HERE)$(TARGET)/run.sh' $@

destroy: check
	@printf 'This removes the $(TARGET) deployment. Type $(TARGET) to continue: '; \
	read -r answer; \
	if [ "$$answer" != '$(TARGET)' ]; then echo 'Not confirmed, nothing was removed.' >&2; exit 1; fi
	@# CONFIRM tells a target that also asks when run directly not to ask twice.
	@CONFIRM='$(TARGET)' bash '$(HERE)$(TARGET)/run.sh' destroy
