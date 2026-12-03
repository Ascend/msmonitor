// TEST-ONLY minimal ServiceHandler stub. The real header comes from the
// upstream dynolog sources, which are not part of this repository. Only the
// type name is needed to compile SimpleJsonServerBase. Wrapper tests provide
// their own handler through the SimpleJsonServer template parameter.
#pragma once

namespace dynolog
{

class ServiceHandler
{
};

}  // namespace dynolog
