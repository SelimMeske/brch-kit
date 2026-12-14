package fake;

import org.gradle.api.tasks.Nested;

/** Stand-in for the project's `kotlin` extension. */
public interface KotlinExt {
    @Nested
    CompilerOptions getCompilerOptions();
}
