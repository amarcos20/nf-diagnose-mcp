process X {
  input: val(v)
  output: path("x")
  script:
  """
  touch x
  """
}
workflow SUB {
  take: ch
  main:
  X(ch)
  X.out.map { f -> f.nope() }.view()
}
