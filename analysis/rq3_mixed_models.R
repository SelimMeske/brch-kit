#!/usr/bin/env Rscript
# RQ3: module-level linear mixed-effects models with lme4 (Bates et al., 2015).
#
#   Rscript analysis/rq3_mixed_models.R data/results
#
# Input:  <results>/tables/rq3_module_times_long.csv, written by ./lab analyze.
#         One row per module and clean build: project, module, variant (old = K1, new = K2),
#         total_ms (compile time of the module), kotlin_lines, compose_share, has_processing.
# Model:  log(compile time) ~ variant * (module size + Compose share + annotation processing)
#         with random intercepts for projects and for modules within projects,
#         as described in Section 5.3 of the proposal.
# Output: <results>/tables/rq3_lme4_fixed_effects.csv, rq3_lme4_random_effects.csv
#         and <results>/rq3_lme4_summary.txt
#
# Reading the result: "variantnew" is the log of the K2/K1 ratio for a module of average
# size without Compose and without annotation processing; exp() of it is the ratio.
# "variantnew:size" tells how the log ratio changes when a module has ten times more lines:
# a negative value means that larger modules gain more from K2.
#
# NOTE: this script was written but could not be run where the kit was built (no R there).
# If it stops with an error, send the message back; the Python analysis (rq3_module_model.csv)
# covers the same question in the meantime.

suppressPackageStartupMessages(library(lme4))
have_lmertest <- requireNamespace("lmerTest", quietly = TRUE)

args <- commandArgs(trailingOnly = TRUE)
out <- if (length(args) >= 1) args[1] else "data/results"
infile <- file.path(out, "tables", "rq3_module_times_long.csv")
if (!file.exists(infile)) stop(paste("Missing", infile, "- run ./lab analyze first"))

d <- read.csv(infile, stringsAsFactors = FALSE)
d <- d[!is.na(d$kotlin_lines) & d$kotlin_lines > 0 & !is.na(d$total_ms) & d$total_ms > 0, ]
if (nrow(d) == 0) stop("No rows with module size information")

d$variant <- factor(d$variant, levels = c("old", "new"))
d$log_time <- log(d$total_ms)
d$size <- log10(d$kotlin_lines) - mean(log10(d$kotlin_lines))
d$compose <- ifelse(is.na(d$compose_share), 0, d$compose_share)
d$processing <- ifelse(is.na(d$has_processing), 0, d$has_processing)
d$module_id <- interaction(d$project, d$module, drop = TRUE)

# Leave out characteristics that do not vary in the data.
terms <- c("size")
if (length(unique(d$compose)) > 1) terms <- c(terms, "compose")
if (length(unique(d$processing)) > 1) terms <- c(terms, "processing")
fixed <- paste0("variant * (", paste(terms, collapse = " + "), ")")

random <- if (length(unique(d$project)) > 1) "(1 | project) + (1 | module_id)" else "(1 | module_id)"
f1 <- as.formula(paste("log_time ~", fixed, "+", random))

fit <- function(f) {
  if (have_lmertest) lmerTest::lmer(f, data = d, REML = TRUE) else lmer(f, data = d, REML = TRUE)
}
m1 <- fit(f1)

# A second model lets the K2 effect differ between modules (random slope). It is reported
# when it fits without warnings and describes the data better (lower AIC).
m2 <- NULL
f2 <- as.formula(paste("log_time ~", fixed, "+", sub("\\(1 \\| module_id\\)", "(1 + variant | module_id)", random)))
m2 <- tryCatch(withCallingHandlers(fit(f2), warning = function(w) stop(w)), error = function(e) NULL)
best <- m1
best_name <- "random intercepts for projects and modules"
if (!is.null(m2) && AIC(m2) < AIC(m1) - 2) {
  best <- m2
  best_name <- "random intercepts for projects and modules, random K2 effect per module"
}

co <- as.data.frame(coef(summary(best)))
co$term <- rownames(co)
ci <- suppressMessages(confint(best, parm = "beta_", method = "Wald"))
co$ci_lo <- ci[co$term, 1]
co$ci_hi <- ci[co$term, 2]
names(co)[names(co) == "Estimate"] <- "estimate"
names(co)[names(co) == "Std. Error"] <- "std_error"
if ("Pr(>|t|)" %in% names(co)) names(co)[names(co) == "Pr(>|t|)"] <- "p"
co$ratio <- exp(co$estimate)
co$model <- best_name
keep <- intersect(c("term", "estimate", "std_error", "ci_lo", "ci_hi", "p", "ratio", "model"), names(co))
write.csv(co[, keep], file.path(out, "tables", "rq3_lme4_fixed_effects.csv"), row.names = FALSE)

vc <- as.data.frame(VarCorr(best))
write.csv(vc, file.path(out, "tables", "rq3_lme4_random_effects.csv"), row.names = FALSE)

sink(file.path(out, "rq3_lme4_summary.txt"))
cat("Model:", best_name, "\n")
cat("Formula:", deparse(formula(best)), "\n")
cat("Rows:", nrow(d), " modules:", length(unique(d$module_id)), " projects:", length(unique(d$project)), "\n")
cat("p-values:", if (have_lmertest) "Satterthwaite approximation (lmerTest)" else "not computed (install the lmerTest package)", "\n\n")
print(summary(best))
if (!is.null(m2)) {
  cat("\nComparison of the two random-effect structures (AIC):\n")
  print(AIC(m1, m2))
}
sink()

cat("Written:", file.path(out, "tables", "rq3_lme4_fixed_effects.csv"), "\n")
