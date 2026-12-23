.. geofileops documentation master file, created by
   sphinx-quickstart on Thu Nov  5 20:17:22 2020.
   You can adapt this file completely to your liking, but it should at least
   contain the root `toctree` directive.

.. currentmodule:: geofileops

====================
Geofileops |version|
====================

Geofileops is a Python toolbox to process large vector files faster.

Most typical GIS operations are available: e.g. :meth:`~buffer`, :meth:`~simplify`,
:meth:`~dissolve`, :meth:`~intersection`,... You can also run custom logic by using
:meth:`~apply`, :meth:`~select` or :meth:`~select_two_layers`.

The spatial operations are tested on GeoPackage and shapefile input files, but
GeoPackage is recommended as it will give better performance. General layer and file
operations can be used on the file formats supported by `GDAL <https://gdal.org>`_.

Different techniques are used under the hood to be able to process large files as fast
as possible:

* Process data in batches.
* Subdivide/merge complex geometries on the fly.
* Process data in different passes.
* Use all available CPU cores.

The following chart gives an impression of the speed improvement that can be expected
when processing larger files. The `benchmarks <https://github.com/geofileops/geobenchmark>`_
typically use input file(s) with 500K polygons, run on a Windows PC with 12 cores
and include I/O.

.. image:: https://github.com/geofileops/geobenchmark/blob/main/results_vector_ops/GeoBenchmark.png?raw=true
   :alt: geobenchmark spatial vector operations performance chart



.. toctree::
   :maxdepth: 1

   Installation <installation>
   User guide <user_guide>
   API reference <reference>
   FAQ <faq>
   Development <development>