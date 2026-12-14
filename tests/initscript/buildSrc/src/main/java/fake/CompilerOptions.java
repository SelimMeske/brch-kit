package fake;

import org.gradle.api.provider.ListProperty;
import org.gradle.api.provider.Property;
import org.gradle.api.tasks.Input;
import org.gradle.api.tasks.Optional;
import org.jetbrains.kotlin.gradle.dsl.KotlinVersion;

public interface CompilerOptions {
    @Input @Optional Property<Boolean> getAllWarningsAsErrors();
    @Input @Optional Property<KotlinVersion> getLanguageVersion();
    @Input @Optional Property<KotlinVersion> getApiVersion();
    @Input ListProperty<String> getFreeCompilerArgs();
}
