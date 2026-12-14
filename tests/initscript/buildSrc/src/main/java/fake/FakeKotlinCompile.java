package fake;

import org.gradle.api.DefaultTask;
import org.gradle.api.tasks.Nested;
import org.gradle.api.tasks.TaskAction;

/** Stand-in for a Kotlin compile task: the class name contains "Kotlin" and it has compilerOptions. */
public abstract class FakeKotlinCompile extends DefaultTask {
    @Nested
    public abstract CompilerOptions getCompilerOptions();

    @TaskAction
    public void run() {
        CompilerOptions o = getCompilerOptions();
        System.out.println("EFFECTIVE " + getPath()
            + " lv=" + o.getLanguageVersion().getOrNull()
            + " api=" + o.getApiVersion().getOrNull()
            + " werror=" + o.getAllWarningsAsErrors().getOrNull()
            + " args=" + o.getFreeCompilerArgs().get());
    }
}
