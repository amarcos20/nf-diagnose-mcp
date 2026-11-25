process SLOW {
    tag "$id"
    input: val(id)
    output: path("x")
    script:
    """
    sleep 60; touch x
    """
}
workflow { SLOW(channel.of(1..30).map { i -> 's' + i }) }
