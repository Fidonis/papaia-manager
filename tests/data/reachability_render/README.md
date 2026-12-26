# Render output of the knowledge map

The files in `catalog/` and `nocatalog/` are what the platform's render and its writers produced
for one small synthetic installation: the manifests and `lints.yaml` of the knowledge map, the
operator's `governance.yaml` and the gateway's routes file. They come from the render of the
platform's release branch 1.16.0 (`tools/lib/knowledge_map.py`), once with a platform catalog
document (the manifests then name servers by catalog id) and once without. `heldback/` is a
catalog render after a second render that withheld the removal of most entries (the platform's
mass-prune guard): seven manifests keep the stamp of the earlier render, `.pending-prune` is the
guard's marker. `allheld/` is the same after a render that would have removed every entry:
all manifests keep the earlier stamp, `lints.yaml` has the new one. They are copied
unchanged; the names of people in them are made up and some are there on purpose, to test that
they are not exported. `tests/test_knowledge_map_reachability.py` is the only user.
