// Canonical XML strings. exportXML must reproduce them byte for byte.

export const INITIAL_XML = `<?xml version="1.0" encoding="UTF-8"?>
<mindmap version="1" theme="light" preset="default" background="dots" grid="20" snap="false">
  <view x="0" y="0" zoom="1"/>
  <defaults>
    <node shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false"/>
    <edge color="#94a3b8" width="2" dash="solid" curve="curved" arrowStart="false" arrowEnd="false"/>
  </defaults>
  <nodes>
    <node id="n1" x="0" y="0" collapsed="false" shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false">
      <text>Central idea</text>
      <note></note>
    </node>
  </nodes>
  <edges></edges>
</mindmap>
`;

// Two roots (n1, n3), one child edge (n1 -> n2) and one link edge (n2 -> n3).
export const FIXTURE_XML = `<?xml version="1.0" encoding="UTF-8"?>
<mindmap version="1" theme="light" preset="default" background="dots" grid="20" snap="false">
  <view x="50" y="0" zoom="1"/>
  <defaults>
    <node shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false"/>
    <edge color="#94a3b8" width="2" dash="solid" curve="curved" arrowStart="false" arrowEnd="false"/>
  </defaults>
  <nodes>
    <node id="n1" x="-200" y="-100" collapsed="false" shape="rounded" w="160" h="48" fill="#ffffff" textColor="#1e293b" borderColor="#6366f1" borderWidth="2" fontSize="16" bold="false" italic="false">
      <text>Project</text>
      <note></note>
    </node>
    <node id="n2" x="20.5" y="-100" collapsed="false" shape="ellipse" w="180" h="60" fill="#e0f2fe" textColor="#0c4a6e" borderColor="#0284c7" borderWidth="3" fontSize="18" bold="true" italic="false">
      <text>Research</text>
      <note>first line
second line</note>
    </node>
    <node id="n3" x="250" y="120" collapsed="false" shape="rect" w="160" h="48" fill="#ffedd5" textColor="#7c2d12" borderColor="#ea580c" borderWidth="2" fontSize="14" bold="false" italic="true">
      <text>Tests &amp; results</text>
      <note></note>
    </node>
  </nodes>
  <edges>
    <edge id="e1" from="n1" to="n2" kind="child" color="#94a3b8" width="2" dash="solid" curve="curved" arrowStart="false" arrowEnd="false">
      <label></label>
    </edge>
    <edge id="e2" from="n2" to="n3" kind="link" color="#ea580c" width="3" dash="dashed" curve="straight" arrowStart="false" arrowEnd="true">
      <label>relates to</label>
    </edge>
  </edges>
</mindmap>
`;
