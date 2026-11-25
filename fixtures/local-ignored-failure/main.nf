process QC {
    tag "$id"
    errorStrategy 'ignore'
    input: tuple val(id), path(reads)
    output: tuple val(id), path("${id}.qc")
    script:
    """
    if ! grep -q READ $reads; then echo "ERROR: no reads in $reads" >&2; exit 1; fi
    grep -c READ $reads > ${id}.qc
    """
}
process MERGE {
    publishDir 'results', mode: 'copy'
    input: path(x)
    output: path("all.txt")
    script:
    """
    cat $x > all.txt
    """
}
workflow {
    ch = channel.fromPath("data/*.txt").map { f -> tuple(f.simpleName, f) }
    QC(ch)
    MERGE(QC.out.map { it -> it[1] }.collect())
}
