params.minq = 20
process TRIM {
    tag "$id"
    input: tuple val(id), path(reads)
    output: tuple val(id), path("${id}.trim.txt")
    script:
    """
    awk 'NR > ${params.minq} / 20' $reads > ${id}.trim.txt
    """
}
process COUNT {
    tag "$id"
    input: tuple val(id), path(reads)
    output: path("${id}.n")
    script:
    """
    wc -l < $reads > ${id}.n
    """
}
process CHECK {
    tag "$id"
    input: tuple val(id), path(reads)
    output: path("${id}.md5")
    script:
    """
    md5sum $reads > ${id}.md5
    """
}
workflow {
    ch = channel.fromPath("data/*.txt").map { f -> tuple(f.simpleName, f) }
    TRIM(ch)
    COUNT(TRIM.out)
    CHECK(ch)
}
