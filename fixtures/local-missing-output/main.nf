process COUNT {
    tag "$id"
    input: tuple val(id), path(reads)
    output: tuple val(id), path("${id}.counts.txt")
    script:
    """
    wc -l < $reads > ${id}_counts.txt
    """
}
process MERGE {
    input: path(x)
    output: path("all.txt")
    script:
    """
    cat $x > all.txt
    """
}
workflow {
    ch = channel.fromPath("data/*.txt").map { f -> tuple(f.simpleName, f) }
    COUNT(ch)
    MERGE(COUNT.out.map { it -> it[1] }.collect())
}
