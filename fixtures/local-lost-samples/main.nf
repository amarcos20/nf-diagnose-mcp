process ALIGN {
    tag "$id"
    input: tuple val(id), path(reads)
    output: tuple val(id), path("${id}.bam")
    script:
    """
    cp $reads ${id}.bam
    """
}
process ANNOTATE {
    tag "$id"
    input: tuple val(id), path(bam), path(bed)
    output: path("${id}.ann")
    script:
    """
    cat $bam $bed > ${id}.ann
    """
}
process REPORT {
    publishDir 'results', mode: 'copy'
    input: path(x)
    output: path("report.txt")
    script:
    """
    cat $x > report.txt
    """
}
workflow {
    ch = channel.fromPath("data/*.txt").map { f -> tuple(f.simpleName, f) }
    beds = channel.fromPath("data/*.bed").map { f -> tuple(f.baseName, f) }
    ALIGN(ch)
    ANNOTATE(ALIGN.out.join(beds))
    REPORT(ANNOTATE.out.collect())
}
