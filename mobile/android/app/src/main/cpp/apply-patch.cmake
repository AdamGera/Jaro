# A changed FetchContent patch step can rerun against an already patched checkout.
execute_process(
    COMMAND "${PATCH_EXECUTABLE}" -p1 -R -f -F0 --dry-run -i "${PATCH_FILE}"
    RESULT_VARIABLE reverse_check OUTPUT_QUIET ERROR_QUIET)
if(NOT reverse_check EQUAL 0)
    execute_process(
        COMMAND "${PATCH_EXECUTABLE}" -p1 -N -t -F0 -i "${PATCH_FILE}"
        COMMAND_ERROR_IS_FATAL ANY)
endif()
