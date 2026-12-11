# primekg_mini.csv: a synthetic test fixture

`primekg_mini.csv` is **synthetic**: 40 rows written by hand in the column layout of PrimeKG's
`kg.csv` (Chandak, Huang and Zitnik, Sci Data 2023). It holds no PrimeKG rows (D27). Every name is
invented ("Testamycin", "fictional fever"), every id starts with `SYN-`, and every source column says
`SYNTHETIC`. The relations between them are made up to exercise `medigraph.primekg` and are not
medical facts.

What the rows cover:

- drug and disease nodes that appear only in other relations (`drug_drug`, `indication`, …);
- `contraindication` rows stored in both directions, as PrimeKG stores them (collapsed to one pair),
  one pair stored forward only, one reverse only, and one forward row repeated;
- a drug–disease pair with only an `indication` row, which must not become a contraindication;
- a disease name written in a different case ("Synthetic Syndrome X") and a name two disease nodes
  share ("doubled disease");
- rows of types the link ignores (`gene/protein`, `effect/phenotype`, `exposure`).
